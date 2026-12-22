"""Tests for the AWS EC2 client.

We use ``botocore.stub.Stubber`` to script EC2 API responses without making
real API calls. The fixture below creates a real boto3 session and EC2 client
and wraps it in a stubber so each test can declaratively queue expected
requests and canned responses.
"""

import base64
import gzip
from collections.abc import Iterator
from typing import Any
from typing import Final

import boto3
import pytest
from botocore.stub import ANY
from botocore.stub import Stubber

from imbue.mngr.errors import MngrError
from imbue.mngr.primitives import PortProtocol
from imbue.mngr.primitives import PublishedPortDeclaration
from imbue.mngr.providers.ssh_utils import generate_ed25519_host_keypair
from imbue.mngr.providers.ssh_utils import generate_ssh_keypair
from imbue.mngr_aws.client import AwsAmiResolutionError
from imbue.mngr_aws.client import AwsVpsClient
from imbue.mngr_aws.client import compress_user_data
from imbue.mngr_aws.config import AutoCreateSecurityGroup
from imbue.mngr_aws.config import DEBIAN_AMI_OWNER_ID
from imbue.mngr_aws.config import ExistingSecurityGroup
from imbue.mngr_aws.testing import _StubbedAwsVpsClient
from imbue.mngr_vps.cloud_init import generate_cloud_init_user_data
from imbue.mngr_vps.errors import VpsApiError
from imbue.mngr_vps.errors import VpsProvisioningError
from imbue.mngr_vps.primitives import VpsInstanceId
from imbue.mngr_vps.primitives import VpsInstanceStatus


def test_ec2_client_is_built_with_bounded_timeouts() -> None:
    # The real (non-stubbed) EC2 client must carry the bounded connect/read
    # timeouts so a slow/blackholed EC2 endpoint fails in seconds rather than
    # hanging on boto3's 60s defaults. Building the client is offline.
    session = boto3.Session(aws_access_key_id="AKIATEST", aws_secret_access_key="secret", region_name="us-east-1")
    client = AwsVpsClient(session=session, region="us-east-1", security_group=ExistingSecurityGroup(id="sg-test"))
    ec2_config = client._ec2().meta.config
    assert ec2_config.connect_timeout == 5
    assert ec2_config.read_timeout == 15
    # max_attempts=2 (two retries) normalizes to total_max_attempts=3 (initial + 2).
    assert ec2_config.retries == {"mode": "standard", "total_max_attempts": 3}


@pytest.fixture()
def stubbed_client() -> Iterator[tuple[AwsVpsClient, Stubber]]:
    """Yield a _StubbedAwsVpsClient whose underlying EC2 client is wrapped in a Stubber.

    Uses the test-only ``_StubbedAwsVpsClient`` subclass (defined in
    ``mngr_aws.testing``) so the production ``AwsVpsClient`` does not carry
    a field whose sole purpose is test orchestration.
    """
    session = boto3.Session(
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )
    ec2 = session.client("ec2", region_name="us-east-1")
    stubber = Stubber(ec2)

    client = _StubbedAwsVpsClient(
        session=session,
        region="us-east-1",
        ami_id="ami-test12345",
        security_group=ExistingSecurityGroup(id="sg-test"),
        stubbed_ec2_client=ec2,
    )

    stubber.activate()
    try:
        yield client, stubber
    finally:
        stubber.deactivate()


@pytest.fixture()
def auto_sg_client() -> Iterator[tuple[AwsVpsClient, Stubber]]:
    """Like ``stubbed_client`` but with ``AutoCreateSecurityGroup`` and a tight CIDR.

    Used by the ensure_security_group tests below, which need the
    auto-create code path. The CIDR is the RFC 5737 documentation-only
    range so the value can never resemble a real IP.
    """
    session = boto3.Session(
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )
    ec2 = session.client("ec2", region_name="us-east-1")
    stubber = Stubber(ec2)
    client = _StubbedAwsVpsClient(
        session=session,
        region="us-east-1",
        ami_id="ami-test",
        security_group=AutoCreateSecurityGroup(name="mngr-aws-test"),
        allowed_ssh_cidrs=("203.0.113.4/32",),
        stubbed_ec2_client=ec2,
    )
    stubber.activate()
    try:
        yield client, stubber
    finally:
        stubber.deactivate()


def _make_stubbed_client(**client_kwargs: Any) -> tuple[AwsVpsClient, Stubber]:
    """Build a ``_StubbedAwsVpsClient`` + (inactive) ``Stubber``, overriding client kwargs.

    Shared spine for the ``create_instance`` variants that need a non-default
    client field (``terminate_on_shutdown`` / ``iam_instance_profile``). Unlike
    the ``stubbed_client`` fixture it does not activate the stubber: the caller
    queues its ``run_instances`` stub and activates so the per-test
    ``expected_params`` stay explicit.
    """
    session = boto3.Session(
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )
    ec2 = session.client("ec2", region_name="us-east-1")
    stubber = Stubber(ec2)
    client = _StubbedAwsVpsClient(
        session=session,
        region="us-east-1",
        ami_id="ami-test12345",
        security_group=ExistingSecurityGroup(id="sg-test"),
        stubbed_ec2_client=ec2,
        **client_kwargs,
    )
    return client, stubber


# create_instance


def test_create_instance(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-0abc123def456"}]},
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            # Default terminate_on_shutdown is False, so an OS shutdown STOPS
            # (resumable idle-pause) rather than terminating the instance.
            "InstanceInitiatedShutdownBehavior": "stop",
            "NetworkInterfaces": ANY,
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
            "KeyName": "key-1",
            # No default IAM instance profile: idle self-stop powers the host
            # off (no EC2 API call), so no profile is attached unless the
            # operator sets iam_instance_profile explicitly.
        },
    )
    instance_id = client.create_instance(
        label="mngr-test-aws-host",
        region="us-east-1",
        plan="t3.small",
        user_data="test-user-data",
        ssh_key_ids=["key-1"],
        tags={"mngr-provider": "test", "mngr-host-id": "h1"},
    )
    assert instance_id == VpsInstanceId("i-0abc123def456")


def test_create_instance_sizes_the_root_volume_from_the_override(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """``root_disk_gb`` (from --aws-root-disk-gb=) sizes the root EBS volume instead of the client's default."""
    client, stubber = stubbed_client
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-0abc123def456"}]},
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": [
                {
                    "DeviceName": "/dev/xvda",
                    "Ebs": {
                        "VolumeSize": 100,
                        "VolumeType": client.root_volume_type,
                        "DeleteOnTermination": True,
                        "Encrypted": True,
                    },
                }
            ],
            "InstanceInitiatedShutdownBehavior": "stop",
            "NetworkInterfaces": ANY,
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
            "KeyName": "key-1",
        },
    )
    client.create_instance(
        label="mngr-test-aws-host",
        region="us-east-1",
        plan="t3.small",
        user_data="test-user-data",
        ssh_key_ids=["key-1"],
        tags={"mngr-provider": "test", "mngr-host-id": "h1"},
        root_disk_gb=100,
    )


def test_create_instance_uses_ami_id_override(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """``ami_id_override`` (from --aws-ami=) wins over the client's configured default AMI."""
    client, stubber = stubbed_client
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-override"}]},
        # Critical assertion: the override (not the client's default ami-test12345) is sent.
        expected_params={
            "ImageId": "ami-override-xyz",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            "NetworkInterfaces": ANY,
            "InstanceInitiatedShutdownBehavior": "stop",
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
        },
    )
    instance_id = client.create_instance(
        label="mngr-test-aws-host",
        region="us-east-1",
        plan="t3.small",
        user_data="test-user-data",
        ssh_key_ids=[],
        tags={},
        ami_id_override="ami-override-xyz",
    )
    assert instance_id == VpsInstanceId("i-override")


def test_create_instance_uses_default_ami_when_override_none(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """When ``ami_id_override`` is None (default), the client's configured AMI flows through."""
    client, stubber = stubbed_client
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-default"}]},
        # The client was built with ami_id="ami-test12345"; that's what should be sent.
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            "NetworkInterfaces": ANY,
            "InstanceInitiatedShutdownBehavior": "stop",
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
        },
    )
    assert client.create_instance(
        label="mngr-test-aws-host",
        region="us-east-1",
        plan="t3.small",
        user_data="test-user-data",
        ssh_key_ids=[],
        tags={},
    ) == VpsInstanceId("i-default")


def test_create_instance_spot_sets_instance_market_options(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """``spot=True`` (from --aws-spot) makes RunInstances see InstanceMarketOptions={MarketType: spot}."""
    client, stubber = stubbed_client
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-spot"}]},
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            "NetworkInterfaces": ANY,
            "InstanceInitiatedShutdownBehavior": "stop",
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
            "InstanceMarketOptions": {"MarketType": "spot"},
        },
    )
    assert client.create_instance(
        label="mngr-test-aws-host",
        region="us-east-1",
        plan="t3.small",
        user_data="test-user-data",
        ssh_key_ids=[],
        tags={},
        spot=True,
    ) == VpsInstanceId("i-spot")


def test_create_instance_no_spot_omits_instance_market_options(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """``spot=False`` (the default) must NOT emit InstanceMarketOptions; the Stubber asserts on shape.

    The expected_params dict is the *full* set of kwargs sent to RunInstances. If
    AwsVpsClient.create_instance ever started leaking ``InstanceMarketOptions`` into
    the on-demand path, this stub would reject the call as a parameter mismatch.
    """
    client, stubber = stubbed_client
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-ondemand"}]},
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            "NetworkInterfaces": ANY,
            "InstanceInitiatedShutdownBehavior": "stop",
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
        },
    )
    assert client.create_instance(
        label="mngr-test-aws-host",
        region="us-east-1",
        plan="t3.small",
        user_data="test-user-data",
        ssh_key_ids=[],
        tags={},
    ) == VpsInstanceId("i-ondemand")


def test_create_instance_terminate_on_shutdown_sets_terminate_behavior() -> None:
    """terminate_on_shutdown=True flips InstanceInitiatedShutdownBehavior to 'terminate'."""
    client, stubber = _make_stubbed_client(terminate_on_shutdown=True)
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-ephemeral"}]},
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            "NetworkInterfaces": ANY,
            "InstanceInitiatedShutdownBehavior": "terminate",
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
        },
    )
    stubber.activate()
    try:
        assert client.create_instance(
            label="mngr-test-aws-host",
            region="us-east-1",
            plan="t3.small",
            user_data="test-user-data",
            ssh_key_ids=[],
            tags={},
        ) == VpsInstanceId("i-ephemeral")
    finally:
        stubber.deactivate()


def test_create_instance_attaches_explicit_iam_instance_profile() -> None:
    """An explicit iam_instance_profile is attached as IamInstanceProfile={"Name": ...}."""
    client, stubber = _make_stubbed_client(iam_instance_profile="custom-profile")
    stubber.add_response(
        "run_instances",
        {"Instances": [{"InstanceId": "i-profile"}]},
        expected_params={
            "ImageId": "ami-test12345",
            "InstanceType": "t3.small",
            "MinCount": 1,
            "MaxCount": 1,
            "UserData": compress_user_data("test-user-data"),
            "BlockDeviceMappings": ANY,
            "NetworkInterfaces": ANY,
            "InstanceInitiatedShutdownBehavior": "stop",
            "MetadataOptions": ANY,
            "TagSpecifications": ANY,
            "IamInstanceProfile": {"Name": "custom-profile"},
        },
    )
    stubber.activate()
    try:
        assert client.create_instance(
            label="mngr-test-aws-host",
            region="us-east-1",
            plan="t3.small",
            user_data="test-user-data",
            ssh_key_ids=[],
            tags={},
        ) == VpsInstanceId("i-profile")
    finally:
        stubber.deactivate()


def test_create_instance_no_instances_raises(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response("run_instances", {"Instances": []})
    with pytest.raises(VpsProvisioningError):
        client.create_instance(
            label="mngr-test-aws-host",
            region="us-east-1",
            plan="t3.small",
            user_data="test",
            ssh_key_ids=[],
            tags={},
        )


def test_create_instance_cross_region_raises(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, _stubber = stubbed_client
    with pytest.raises(VpsApiError, match="Cross-region create not supported"):
        client.create_instance(
            label="mngr-test-aws-host",
            region="eu-west-1",
            plan="t3.small",
            user_data="test",
            ssh_key_ids=[],
            tags={},
        )


# destroy_instance / get_instance_status / get_instance_ip / list_instances


def test_destroy_instance(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "terminate_instances",
        {"TerminatingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    client.destroy_instance(VpsInstanceId("i-abc"))


def test_set_instance_tags_upserts_via_create_tags(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """set_instance_tags issues CreateTags (an upsert) with the given Resources + Tags.

    This backs the rename re-stamp of the EC2 ``Name`` identity tag offline
    discovery reads.
    """
    client, stubber = stubbed_client
    stubber.add_response(
        "create_tags",
        {},
        expected_params={
            "Resources": ["i-abc"],
            "Tags": [{"Key": "Name", "Value": "mngr-renamed"}],
        },
    )
    client.set_instance_tags(VpsInstanceId("i-abc"), {"Name": "mngr-renamed"})
    stubber.assert_no_pending_responses()


def test_stop_instance(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """stop_instance issues StopInstances and waits for the terminal 'stopped' state."""
    client, stubber = stubbed_client
    stubber.add_response(
        "stop_instances",
        {"StoppingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"], "Force": False},
    )
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopped"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    client.stop_instance(VpsInstanceId("i-abc"))


def test_stop_instance_forced_asks_ec2_to_force_the_stop(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """A forced stop sends ``Force`` so an instance whose OS no longer answers still reaches 'stopped'."""
    client, stubber = stubbed_client
    stubber.add_response(
        "stop_instances",
        {"StoppingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"], "Force": True},
    )
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopped"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    client.stop_instance(VpsInstanceId("i-abc"), is_forced=True)
    stubber.assert_no_pending_responses()


def test_stop_instance_times_out_if_not_stopped(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """A zero timeout means the wait never observes 'stopped' and raises.

    ``wait_for`` makes one final condition check after the (already-expired)
    timeout, so a single ``describe_instances`` (returning the still-stopping
    state) is consumed before the VpsProvisioningError is raised.
    """
    client, stubber = stubbed_client
    stubber.add_response(
        "stop_instances",
        {"StoppingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"], "Force": False},
    )
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopping"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    with pytest.raises(VpsProvisioningError, match="did not reach state 'stopped'"):
        client.stop_instance(VpsInstanceId("i-abc"), timeout_seconds=0.0)


def test_start_instance_returns_new_public_ip(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """start_instance issues StartInstances and returns the (fresh) public IP once running."""
    client, stubber = stubbed_client
    # start_instance first checks the state (to wait out a `stopping` instance);
    # here it is already stopped, so it proceeds straight to StartInstances.
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopped"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    stubber.add_response(
        "start_instances",
        {"StartingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    # wait_for_instance_active polls get_instance_status (running) then get_instance_ip.
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "running"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    stubber.add_response(
        "describe_instances",
        {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": "i-abc",
                            "State": {"Name": "running"},
                            "PublicIpAddress": "5.6.7.8",
                        }
                    ]
                }
            ]
        },
        expected_params={"InstanceIds": ["i-abc"]},
    )
    assert client.start_instance(VpsInstanceId("i-abc")) == "5.6.7.8"


def test_start_instance_times_out_if_not_active(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """A zero timeout means the activeness wait never succeeds and raises."""
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopped"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    stubber.add_response(
        "start_instances",
        {"StartingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    with pytest.raises(VpsProvisioningError, match="did not become active"):
        client.start_instance(VpsInstanceId("i-abc"), timeout_seconds=0.0)


def test_start_instance_waits_for_stopped_when_still_stopping(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """A still-``stopping`` instance is waited out to ``stopped`` before StartInstances is issued.

    AWS rejects start-instances on a stopping instance (IncorrectInstanceState), so
    resuming a host caught mid-stop (e.g. just powered off by the idle watcher) must
    first wait for the terminal stopped state.
    """
    client, stubber = stubbed_client
    # Initial state check: still stopping.
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopping"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    # _wait_for_instance_state polls until stopped.
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "stopped"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    stubber.add_response(
        "start_instances",
        {"StartingInstances": [{"InstanceId": "i-abc"}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    # wait_for_instance_active polls get_instance_status (running) then get_instance_ip.
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-abc", "State": {"Name": "running"}}]}]},
        expected_params={"InstanceIds": ["i-abc"]},
    )
    stubber.add_response(
        "describe_instances",
        {
            "Reservations": [
                {"Instances": [{"InstanceId": "i-abc", "State": {"Name": "running"}, "PublicIpAddress": "5.6.7.8"}]}
            ]
        },
        expected_params={"InstanceIds": ["i-abc"]},
    )
    assert client.start_instance(VpsInstanceId("i-abc")) == "5.6.7.8"


def test_get_instance_status_running(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "running"}}]}]},
        expected_params={"InstanceIds": ["i-1"]},
    )
    assert client.get_instance_status(VpsInstanceId("i-1")) == VpsInstanceStatus.ACTIVE


def test_get_instance_status_stopped(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "stopped"}}]}]},
        expected_params={"InstanceIds": ["i-1"]},
    )
    assert client.get_instance_status(VpsInstanceId("i-1")) == VpsInstanceStatus.HALTED


def test_get_instance_status_pending(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "pending"}}]}]},
        expected_params={"InstanceIds": ["i-1"]},
    )
    assert client.get_instance_status(VpsInstanceId("i-1")) == VpsInstanceStatus.PENDING


def test_get_instance_status_no_reservations(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {"Reservations": []},
        expected_params={"InstanceIds": ["i-1"]},
    )
    assert client.get_instance_status(VpsInstanceId("i-1")) == VpsInstanceStatus.UNKNOWN


def test_get_instance_status_instance_not_found_returns_unknown(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """The specific InvalidInstanceID.NotFound code maps to UNKNOWN (instance deleted upstream)."""
    client, stubber = stubbed_client
    stubber.add_client_error(
        "describe_instances",
        service_error_code="InvalidInstanceID.NotFound",
        service_message="The instance ID 'i-missing' does not exist",
        http_status_code=400,
        expected_params={"InstanceIds": ["i-missing"]},
    )
    assert client.get_instance_status(VpsInstanceId("i-missing")) == VpsInstanceStatus.UNKNOWN


def test_get_instance_status_unrelated_not_found_surfaces(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """Regression: other ``*.NotFound`` codes must NOT be silently swallowed as UNKNOWN."""
    client, stubber = stubbed_client
    stubber.add_client_error(
        "describe_instances",
        service_error_code="InvalidSubnetID.NotFound",
        service_message="The subnet ID 'subnet-x' does not exist",
        http_status_code=400,
        expected_params={"InstanceIds": ["i-1"]},
    )
    with pytest.raises(VpsApiError, match="InvalidSubnetID.NotFound"):
        client.get_instance_status(VpsInstanceId("i-1"))


def test_get_instance_ip(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": "i-1",
                            "State": {"Name": "running"},
                            "PublicIpAddress": "1.2.3.4",
                        }
                    ]
                }
            ]
        },
        expected_params={"InstanceIds": ["i-1"]},
    )
    assert client.get_instance_ip(VpsInstanceId("i-1")) == "1.2.3.4"


def test_get_instance_ip_not_ready(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {"Reservations": [{"Instances": [{"InstanceId": "i-1", "State": {"Name": "pending"}}]}]},
        expected_params={"InstanceIds": ["i-1"]},
    )
    with pytest.raises(VpsProvisioningError):
        client.get_instance_ip(VpsInstanceId("i-1"))


def test_list_instances_filters_by_provider_tag(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instances",
        {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": "i-1",
                            "State": {"Name": "running"},
                            "PublicIpAddress": "10.0.0.1",
                            "Tags": [
                                {"Key": "mngr-provider", "Value": "test"},
                                {"Key": "mngr-host-id", "Value": "h1"},
                            ],
                        }
                    ]
                }
            ]
        },
        expected_params={
            "Filters": [
                {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
                {"Name": "tag:mngr-provider", "Values": ["test"]},
            ]
        },
    )
    instances = client.list_instances(provider_tag="test")
    assert len(instances) == 1
    assert instances[0]["id"] == "i-1"
    assert instances[0]["main_ip"] == "10.0.0.1"
    assert "mngr-provider=test" in instances[0]["tags"]


def test_list_instances_translates_client_errors(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    """Regression: ClientError raised during pagination must surface as VpsApiError.

    Without translation, a raw botocore.ClientError would bypass the
    (HostConnectionError, MngrError) handler in the shared discovery
    flow and crash listing instead of being surfaced as a warning.
    """
    client, stubber = stubbed_client
    stubber.add_client_error(
        "describe_instances",
        service_error_code="UnauthorizedOperation",
        service_message="not authorized",
        http_status_code=403,
    )
    with pytest.raises(VpsApiError, match="UnauthorizedOperation"):
        client.list_instances(provider_tag="test")


# Key pairs


def test_upload_ssh_key(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "import_key_pair",
        {"KeyName": "mngr-test-h1", "KeyFingerprint": "ab:cd"},
        expected_params={"KeyName": "mngr-test-h1", "PublicKeyMaterial": b"ssh-ed25519 AAAA test"},
    )
    key_id = client.upload_ssh_key("mngr-test-h1", "ssh-ed25519 AAAA test")
    assert key_id == "mngr-test-h1"


def test_delete_ssh_key(stubbed_client: tuple[AwsVpsClient, Stubber]) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "delete_key_pair",
        {},
        expected_params={"KeyName": "mngr-test-h1"},
    )
    client.delete_ssh_key("mngr-test-h1")


# ensure_security_group


def test_ensure_security_group_returns_preset_id_when_provided(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, _stubber = stubbed_client
    result = client.ensure_security_group()
    assert result.security_group_id == "sg-test"
    # A caller-supplied ExistingSecurityGroup is never created by prepare.
    assert result.was_created is False


def test_ensure_security_group_auto_create_warns_when_no_cidrs(log_warnings: list[str]) -> None:
    """Empty allowed_ssh_cidrs creates/reuses the SG with no ingress and logs a warning.

    Mirrors how Vultr/OVH provisioning behaves in this monorepo (no provider-managed firewall);
    the empty case is a "I'll wire my own ingress later" signal, not a fail-closed gate.

    No ``authorize_security_group_ingress`` calls are issued: real AWS rejects an
    IpPermission with no source set, so the SG keeps its default of zero ingress rules
    (which is exactly the documented "wire it yourself" shape). The absence of
    authorize stubs below is part of the assertion -- the Stubber would raise on any
    unexpected API call.
    """
    session = boto3.Session(
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )
    ec2 = session.client("ec2", region_name="us-east-1")
    stubber = Stubber(ec2)
    client = _StubbedAwsVpsClient(
        session=session,
        region="us-east-1",
        ami_id="ami-test",
        security_group=AutoCreateSecurityGroup(name="mngr-aws-empty"),
        allowed_ssh_cidrs=(),
        stubbed_ec2_client=ec2,
    )
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-empty", "GroupName": "mngr-aws-empty"}]},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-empty"]}]},
    )
    stubber.activate()
    try:
        result = client.ensure_security_group()
    finally:
        stubber.deactivate()
    assert result.security_group_id == "sg-empty"
    assert result.was_created is False
    assert any("allowed_ssh_cidrs is empty" in msg for msg in log_warnings)


def test_ensure_security_group_auto_create_warns_when_open_to_internet(log_warnings: list[str]) -> None:
    """0.0.0.0/0 is the default but should still produce a visible warning at provision time."""
    session = boto3.Session(
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )
    ec2 = session.client("ec2", region_name="us-east-1")
    stubber = Stubber(ec2)
    client = _StubbedAwsVpsClient(
        session=session,
        region="us-east-1",
        ami_id="ami-test",
        security_group=AutoCreateSecurityGroup(name="mngr-aws-open"),
        allowed_ssh_cidrs=("0.0.0.0/0",),
        stubbed_ec2_client=ec2,
    )
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-open", "GroupName": "mngr-aws-open"}]},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-open"]}]},
    )
    stubber.add_response("authorize_security_group_ingress", {})
    stubber.add_response("authorize_security_group_ingress", {})
    stubber.activate()
    try:
        result = client.ensure_security_group()
    finally:
        stubber.deactivate()
    assert result.security_group_id == "sg-open"
    assert result.was_created is False
    assert any("0.0.0.0/0" in msg for msg in log_warnings)


def test_ensure_security_group_reuses_existing_sg_when_found(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-existing", "GroupName": "mngr-aws-test"}]},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    # One call per port: tcp/22 and tcp/container_ssh_port (default 2222).
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-existing", "IpPermissions": ANY},
    )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-existing", "IpPermissions": ANY},
    )
    result = client.ensure_security_group()
    assert result.security_group_id == "sg-existing"
    assert result.was_created is False


def test_ensure_security_group_skips_authorize_when_ingress_already_present(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """Read-only-first: when the SG already permits the required ingress, no write call is issued.

    This is the path minds' auto-prepare relies on with a describe-only AWS key:
    an already-prepared region must succeed without ``AuthorizeSecurityGroupIngress``.
    The absence of any authorize stub below is the assertion -- the Stubber raises
    on any unexpected API call. The describe response carries both required ports
    (tcp/22 and tcp/2222) already open to the configured CIDR.
    """
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {
            "SecurityGroups": [
                {
                    "GroupId": "sg-ready",
                    "GroupName": "mngr-aws-test",
                    "IpPermissions": [
                        {
                            "IpProtocol": "tcp",
                            "FromPort": 22,
                            "ToPort": 22,
                            "IpRanges": [{"CidrIp": "203.0.113.4/32"}],
                        },
                        {
                            "IpProtocol": "tcp",
                            "FromPort": 2222,
                            "ToPort": 2222,
                            "IpRanges": [{"CidrIp": "203.0.113.4/32"}],
                        },
                    ],
                }
            ]
        },
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    result = client.ensure_security_group()
    assert result.security_group_id == "sg-ready"
    assert result.was_created is False


def test_ensure_security_group_authorizes_when_one_port_missing(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """When the SG exists but a required port is not yet open, fall through to authorize.

    tcp/22 is already present; tcp/2222 is missing, so the read-only-first check
    must NOT short-circuit -- both ports get re-authorized idempotently.
    """
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {
            "SecurityGroups": [
                {
                    "GroupId": "sg-partial",
                    "GroupName": "mngr-aws-test",
                    "IpPermissions": [
                        {
                            "IpProtocol": "tcp",
                            "FromPort": 22,
                            "ToPort": 22,
                            "IpRanges": [{"CidrIp": "203.0.113.4/32"}],
                        },
                    ],
                }
            ]
        },
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-partial", "IpPermissions": ANY},
    )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-partial", "IpPermissions": ANY},
    )
    result = client.ensure_security_group()
    assert result.security_group_id == "sg-partial"
    assert result.was_created is False


def test_ensure_security_group_creates_sg_when_missing(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": []},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    stubber.add_response(
        "create_security_group",
        {"GroupId": "sg-new"},
        expected_params={"GroupName": "mngr-aws-test", "Description": ANY},
    )
    # One call per port: tcp/22 and tcp/container_ssh_port (default 2222).
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-new", "IpPermissions": ANY},
    )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-new", "IpPermissions": ANY},
    )
    result = client.ensure_security_group()
    assert result.security_group_id == "sg-new"
    assert result.was_created is True


def test_ensure_security_group_duplicate_on_one_port_does_not_drop_the_other(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """Regression: prior implementation batched both ports and lost the second when one was a duplicate."""
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-existing", "GroupName": "mngr-aws-test"}]},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    # tcp/22 already exists -> duplicate (swallowed). tcp/container_ssh_port still gets added.
    stubber.add_client_error(
        "authorize_security_group_ingress",
        service_error_code="InvalidPermission.Duplicate",
        service_message="permission already exists",
        http_status_code=400,
        expected_params={"GroupId": "sg-existing", "IpPermissions": ANY},
    )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-existing", "IpPermissions": ANY},
    )
    result = client.ensure_security_group()
    assert result.security_group_id == "sg-existing"
    assert result.was_created is False


# delete_security_group (inverse of ensure; used by `mngr aws cleanup`)


def test_delete_security_group_deletes_when_present(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """An auto-created SG is looked up by name and deleted, returning its id."""
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-existing", "GroupName": "mngr-aws-test"}]},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    stubber.add_response("delete_security_group", {}, expected_params={"GroupId": "sg-existing"})
    assert client.delete_security_group() == "sg-existing"


def test_delete_security_group_is_noop_when_missing(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """When no SG matches the name, delete is skipped and None is returned (idempotent)."""
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": []},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    assert client.delete_security_group() is None


def test_delete_security_group_refuses_externally_managed_sg(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """An ``ExistingSecurityGroup`` is user-owned; delete must raise without any API call."""
    client, _stubber = stubbed_client
    with pytest.raises(MngrError, match="externally-managed"):
        client.delete_security_group()


# resolve_security_group_id (lookup-only; used by create_instance hot path)


def test_resolve_security_group_id_returns_preset_id_when_provided(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, _stubber = stubbed_client
    assert client.resolve_security_group_id() == "sg-test"


def test_resolve_security_group_id_returns_existing_sg_id_without_authorizing(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """Lookup-only path: must NOT call authorize_security_group_ingress."""
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-existing", "GroupName": "mngr-aws-test"}]},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    # If resolve_security_group_id accidentally calls authorize, the stubber
    # would fail on an unexpected API call -- so the absence of an
    # authorize_security_group_ingress stub here is part of the assertion.
    assert client.resolve_security_group_id() == "sg-existing"


def test_resolve_security_group_id_raises_with_prepare_hint_when_missing(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """Missing SG must surface as a clear "run `mngr aws prepare`" error, not a CreateSecurityGroup attempt."""
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": []},
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    with pytest.raises(MngrError, match="mngr aws prepare"):
        client.resolve_security_group_id()


def test_resolve_security_group_id_raises_on_multi_vpc_name_collision(
    auto_sg_client: tuple[AwsVpsClient, Stubber],
) -> None:
    """When the same name exists in multiple VPCs, refuse to guess."""
    client, stubber = auto_sg_client
    stubber.add_response(
        "describe_security_groups",
        {
            "SecurityGroups": [
                {"GroupId": "sg-vpc-a", "GroupName": "mngr-aws-test", "VpcId": "vpc-a"},
                {"GroupId": "sg-vpc-b", "GroupName": "mngr-aws-test", "VpcId": "vpc-b"},
            ]
        },
        expected_params={"Filters": [{"Name": "group-name", "Values": ["mngr-aws-test"]}]},
    )
    with pytest.raises(MngrError, match="Found 2 security groups"):
        client.resolve_security_group_id()


# Default AMI resolution

_X86_INSTANCE_TYPE = "t3.small"
_ARM_INSTANCE_TYPE = "t4g.small"


def _describe_instance_types_params(instance_type: str) -> dict[str, list[str]]:
    return {"InstanceTypes": [instance_type]}


def _describe_instance_types_response(instance_type: str, architectures: list[str]) -> dict[str, list[dict[str, Any]]]:
    return {
        "InstanceTypes": [
            {"InstanceType": instance_type, "ProcessorInfo": {"SupportedArchitectures": architectures}},
        ]
    }


def _describe_debian_images_params(name_pattern: str, architecture: str) -> dict[str, Any]:
    return {
        "Owners": [DEBIAN_AMI_OWNER_ID],
        "Filters": [
            {"Name": "name", "Values": [name_pattern]},
            {"Name": "architecture", "Values": [architecture]},
            {"Name": "state", "Values": ["available"]},
        ],
    }


_DESCRIBE_AMD64_IMAGES_PARAMS = _describe_debian_images_params("debian-13-amd64-*", "x86_64")
_DESCRIBE_ARM64_IMAGES_PARAMS = _describe_debian_images_params("debian-13-arm64-*", "arm64")


def _queue_x86_instance_type(stubber: Stubber) -> None:
    stubber.add_response(
        "describe_instance_types",
        _describe_instance_types_response(_X86_INSTANCE_TYPE, ["x86_64"]),
        _describe_instance_types_params(_X86_INSTANCE_TYPE),
    )


def test_resolve_default_ami_id_picks_the_newest_debian_13_image(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    _queue_x86_instance_type(stubber)
    stubber.add_response(
        "describe_images",
        {
            "Images": [
                {"ImageId": "ami-older", "CreationDate": "2026-07-22T10:00:00.000Z"},
                {"ImageId": "ami-newest", "CreationDate": "2026-09-14T08:30:00.000Z"},
            ]
        },
        _DESCRIBE_AMD64_IMAGES_PARAMS,
    )

    assert client.resolve_default_ami_id(_X86_INSTANCE_TYPE) == "ami-newest"
    stubber.assert_no_pending_responses()


def test_resolve_default_ami_id_picks_the_arm64_image_for_a_graviton_instance_type(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instance_types",
        _describe_instance_types_response(_ARM_INSTANCE_TYPE, ["arm64"]),
        _describe_instance_types_params(_ARM_INSTANCE_TYPE),
    )
    stubber.add_response(
        "describe_images",
        {"Images": [{"ImageId": "ami-arm64", "CreationDate": "2026-09-14T08:30:00.000Z"}]},
        _DESCRIBE_ARM64_IMAGES_PARAMS,
    )

    assert client.resolve_default_ami_id(_ARM_INSTANCE_TYPE) == "ami-arm64"
    stubber.assert_no_pending_responses()


def test_resolve_default_ami_id_is_cached_per_instance_type_and_architecture(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    # One DescribeInstanceTypes per instance type and one DescribeImages per
    # architecture are queued: any further API call would fail the stubber, so
    # the repeated resolves below must be served from the caches.
    _queue_x86_instance_type(stubber)
    stubber.add_response(
        "describe_images",
        {"Images": [{"ImageId": "ami-cached", "CreationDate": "2026-09-14T08:30:00.000Z"}]},
        _DESCRIBE_AMD64_IMAGES_PARAMS,
    )
    stubber.add_response(
        "describe_instance_types",
        _describe_instance_types_response("m6i.large", ["x86_64"]),
        _describe_instance_types_params("m6i.large"),
    )

    assert client.resolve_default_ami_id(_X86_INSTANCE_TYPE) == "ami-cached"
    assert client.resolve_default_ami_id(_X86_INSTANCE_TYPE) == "ami-cached"
    assert client.resolve_default_ami_id("m6i.large") == "ami-cached"
    stubber.assert_no_pending_responses()


def test_resolve_default_ami_id_raises_when_debian_publishes_no_matching_image(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    _queue_x86_instance_type(stubber)
    stubber.add_response("describe_images", {"Images": []}, _DESCRIBE_AMD64_IMAGES_PARAMS)

    with pytest.raises(AwsAmiResolutionError, match="no available debian-13-amd64-\\* .* AMI in region 'us-east-1'"):
        client.resolve_default_ami_id(_X86_INSTANCE_TYPE)


def test_resolve_default_ami_id_raises_when_the_instance_type_has_no_debian_architecture(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instance_types",
        _describe_instance_types_response("mac2.metal", ["x86_64_mac"]),
        _describe_instance_types_params("mac2.metal"),
    )

    with pytest.raises(AwsAmiResolutionError, match="'mac2.metal' .* supports architectures \\['x86_64_mac'\\]"):
        client.resolve_default_ami_id("mac2.metal")
    stubber.assert_no_pending_responses()


def test_resolve_default_ami_id_wraps_a_describe_instance_types_failure(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    stubber.add_client_error(
        "describe_instance_types",
        service_error_code="InvalidInstanceType",
        service_message="no such type",
        http_status_code=400,
        expected_params=_describe_instance_types_params("t3.nonexistent"),
    )

    with pytest.raises(AwsAmiResolutionError, match="architecture of instance type 't3.nonexistent'"):
        client.resolve_default_ami_id("t3.nonexistent")


def test_resolve_default_ami_id_wraps_a_describe_images_failure(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    _queue_x86_instance_type(stubber)
    stubber.add_client_error(
        "describe_images",
        service_error_code="UnauthorizedOperation",
        service_message="not allowed",
        http_status_code=403,
        expected_params=_DESCRIBE_AMD64_IMAGES_PARAMS,
    )

    with pytest.raises(AwsAmiResolutionError, match="Could not list Debian AMIs in region 'us-east-1'"):
        client.resolve_default_ami_id(_X86_INSTANCE_TYPE)


# Instance shape


def test_get_instance_shape_reports_the_described_instance_type_and_the_root_volume(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instance_types",
        {
            "InstanceTypes": [
                {
                    "InstanceType": _X86_INSTANCE_TYPE,
                    "VCpuInfo": {"DefaultVCpus": 2},
                    "MemoryInfo": {"SizeInMiB": 2048},
                }
            ]
        },
        _describe_instance_types_params(_X86_INSTANCE_TYPE),
    )

    shape = client.get_instance_shape(VpsInstanceId("i-0123"), _X86_INSTANCE_TYPE)

    assert shape is not None
    assert shape.vcpu_count == 2
    assert shape.memory_mib == 2048
    assert shape.root_disk_gb == client.root_volume_size_gb
    stubber.assert_no_pending_responses()


def test_get_instance_shape_is_none_when_ec2_describes_no_such_instance_type(
    stubbed_client: tuple[AwsVpsClient, Stubber],
) -> None:
    client, stubber = stubbed_client
    stubber.add_response(
        "describe_instance_types", {"InstanceTypes": []}, _describe_instance_types_params("t9.nonexistent")
    )

    assert client.get_instance_shape(VpsInstanceId("i-0123"), "t9.nonexistent") is None


# ensure_security_group with published ports

_UDP_59000 = PublishedPortDeclaration(guest_port=59000, protocol=PortProtocol.UDP)
_PUBLISHED_SG_FILTER = {"Filters": [{"Name": "group-name", "Values": ["mngr-aws-published"]}]}


def _published_ports_client(
    allowed_ssh_cidrs: tuple[str, ...], published_ports: tuple[PublishedPortDeclaration, ...]
) -> tuple[AwsVpsClient, Stubber]:
    session = boto3.Session(
        aws_access_key_id="AKIATEST",
        aws_secret_access_key="secret",
        region_name="us-east-1",
    )
    ec2 = session.client("ec2", region_name="us-east-1")
    client = _StubbedAwsVpsClient(
        session=session,
        region="us-east-1",
        ami_id="ami-test",
        security_group=AutoCreateSecurityGroup(name="mngr-aws-published"),
        allowed_ssh_cidrs=allowed_ssh_cidrs,
        published_ports=published_ports,
        stubbed_ec2_client=ec2,
    )
    return client, Stubber(ec2)


def _every_source_permission(protocol: str, port: int) -> dict[str, Any]:
    return {"IpProtocol": protocol, "FromPort": port, "ToPort": port, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}


def test_ensure_security_group_opens_published_ports_from_every_source() -> None:
    """A published port is authorized from every source for its own protocol, beside the SSH rules."""
    client, stubber = _published_ports_client(("203.0.113.4/32",), (_UDP_59000,))
    stubber.add_response("describe_security_groups", {"SecurityGroups": []}, expected_params=_PUBLISHED_SG_FILTER)
    stubber.add_response(
        "create_security_group",
        {"GroupId": "sg-published"},
        expected_params={"GroupName": "mngr-aws-published", "Description": ANY},
    )
    for _ in range(2):
        stubber.add_response(
            "authorize_security_group_ingress", {}, expected_params={"GroupId": "sg-published", "IpPermissions": ANY}
        )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-published", "IpPermissions": [_every_source_permission("udp", 59000)]},
    )
    stubber.activate()
    try:
        result = client.ensure_security_group()
        stubber.assert_no_pending_responses()
    finally:
        stubber.deactivate()
    assert result.was_created is True


def test_ensure_security_group_authorizes_a_missing_published_port_on_an_otherwise_ready_group() -> None:
    """The read-only-first check treats a published port like the SSH ports: absent means authorize."""
    client, stubber = _published_ports_client(("203.0.113.4/32",), (_UDP_59000,))
    ssh_permissions = [
        {"IpProtocol": "tcp", "FromPort": port, "ToPort": port, "IpRanges": [{"CidrIp": "203.0.113.4/32"}]}
        for port in (22, 2222)
    ]
    stubber.add_response(
        "describe_security_groups",
        {
            "SecurityGroups": [
                {"GroupId": "sg-ssh-only", "GroupName": "mngr-aws-published", "IpPermissions": ssh_permissions}
            ]
        },
        expected_params=_PUBLISHED_SG_FILTER,
    )
    for _ in range(3):
        stubber.add_response(
            "authorize_security_group_ingress", {}, expected_params={"GroupId": "sg-ssh-only", "IpPermissions": ANY}
        )
    stubber.activate()
    try:
        result = client.ensure_security_group()
        stubber.assert_no_pending_responses()
    finally:
        stubber.deactivate()
    assert result.security_group_id == "sg-ssh-only"
    assert result.was_created is False


def test_ensure_security_group_opens_published_ports_even_with_no_ssh_cidrs() -> None:
    """Published ports are independent of the SSH allow-list, so an empty one still authorizes them."""
    tcp_8080 = PublishedPortDeclaration(guest_port=8080, protocol=PortProtocol.TCP)
    client, stubber = _published_ports_client((), (tcp_8080,))
    stubber.add_response(
        "describe_security_groups",
        {"SecurityGroups": [{"GroupId": "sg-nossh", "GroupName": "mngr-aws-published", "IpPermissions": []}]},
        expected_params=_PUBLISHED_SG_FILTER,
    )
    stubber.add_response(
        "authorize_security_group_ingress",
        {},
        expected_params={"GroupId": "sg-nossh", "IpPermissions": [_every_source_permission("tcp", 8080)]},
    )
    stubber.activate()
    try:
        client.ensure_security_group()
        stubber.assert_no_pending_responses()
    finally:
        stubber.deactivate()


# What RunInstances rejects: the base64-encoded user data, as the API reports it
# ("Encoded User data is limited to 25600 bytes").
_EC2_ENCODED_USER_DATA_CAP_BYTES: Final[int] = 25600


def test_compress_user_data_round_trips_the_real_cloud_init_script_and_fits_the_ec2_cap() -> None:
    """The largest VPS cloud-init script fits EC2's encoded cap once compressed, and decompresses to itself."""
    host_private_key, host_public_key = generate_ed25519_host_keypair()
    _, authorized_user_public_key = generate_ssh_keypair()
    script = generate_cloud_init_user_data(
        host_private_key=host_private_key,
        host_public_key=host_public_key,
        install_gvisor_runtime=True,
        auto_shutdown_seconds=3600,
        authorized_user_public_key=authorized_user_public_key,
    )

    compressed = compress_user_data(script)

    assert gzip.decompress(compressed).decode("utf-8") == script
    assert len(base64.b64encode(compressed)) < _EC2_ENCODED_USER_DATA_CAP_BYTES
    assert compress_user_data(script) == compressed

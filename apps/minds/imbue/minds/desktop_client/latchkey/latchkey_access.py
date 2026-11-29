"""What the routes about a machine's connections reach this computer's latchkey through."""

from pathlib import Path

from pydantic import ConfigDict
from pydantic import Field

from imbue.imbue_common.frozen_model import FrozenModel
from imbue.minds.desktop_client.latchkey.gateway_client import LatchkeyGatewayClient
from imbue.minds.desktop_client.latchkey.handlers.messaging import MngrMessageSender
from imbue.mngr_latchkey.core import Latchkey
from imbue.mngr_latchkey.mcp_metadata import FetchJson
from imbue.mngr_latchkey.services_catalog import ServicesCatalog


class LatchkeyAccess(FrozenModel):
    """This computer's latchkey, its gateway's client, and what a verdict on a request is recorded and sent with."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    data_dir: Path = Field(description="Imbue Studio's data directory, which holds the log of verdicts")
    latchkey: Latchkey = Field(description="This computer's latchkey, which owns every machine's store")
    services_catalog: ServicesCatalog = Field(
        description="The catalog of this computer, which names the custom services of every machine it manages"
    )
    gateway_client: LatchkeyGatewayClient = Field(
        description="The client of this computer's gateway, which reads and writes the policies and holds the requests"
    )
    mngr_message_sender: MngrMessageSender = Field(description="Sends an agent the notice of a verdict")
    fetch_well_known_json: FetchJson = Field(
        description="Reads the sign-in metadata an MCP server publishes, for checking a registration against it"
    )

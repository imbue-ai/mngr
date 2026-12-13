from imbue.mngr_schedule.implementations.modal.verification import build_verification_env


def test_build_verification_env_drops_modal_force_build_and_keeps_everything_else() -> None:
    deploy_env = {
        "MODAL_FORCE_BUILD": "1",
        "MODAL_ENVIRONMENT": "env-71942",
        "SCHEDULE_DEPLOY_CONFIG": '{"app_name": "app-71942"}',
    }

    verification_env = build_verification_env(deploy_env)

    assert verification_env == {
        "MODAL_ENVIRONMENT": "env-71942",
        "SCHEDULE_DEPLOY_CONFIG": '{"app_name": "app-71942"}',
    }

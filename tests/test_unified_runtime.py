from lighthouse.runtime import RuntimeCoordinator, RuntimeServices
from lighthouse.config import Settings


def test_coordinator_routes_lifecycle_and_declares_basic_memory_limits():
    class Backend:
        def start(self, **kwargs):
            return kwargs
        def snapshot(self, run_id):
            return {"id": run_id}
        def advance(self, run_id):
            return {"advanced": run_id}
        def provide_input(self, run_id, *, actor, message):
            return {"message": message}
    coordinator = RuntimeCoordinator(Backend(), conversations=True)
    assert coordinator.start(conversation_id="a") == {"conversation_id": "a"}
    assert coordinator.advance("r") == {"advanced": "r"}
    assert coordinator.snapshot("r") == {"id": "r"}
    assert coordinator.provide_input("r", actor="a", message="m") == {"message": "m"}
    metadata = coordinator.capabilities(Settings(database_url="", api_key="x" * 20))
    assert metadata["memory_store"] == "in_memory"
    assert not metadata["durable_memory"]
    backend = Backend()
    services = RuntimeServices(memory="store")
    services.bind(backend)
    assert backend.memory == "store" and backend.services is services

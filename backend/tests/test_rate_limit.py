from collections.abc import Iterator

import pytest
from httpx import AsyncClient

from api.main import limiter


@pytest.fixture(autouse=True)
def reset_limiter() -> Iterator[None]:
    limiter.reset()
    yield
    limiter.reset()


async def test_limite_appliquee_aux_routes_des_routers(client: AsyncClient) -> None:
    """La 121e requête en une minute doit être refusée.

    Garde-fou : certaines versions de FastAPI désactivent slowapi sans erreur.
    """
    statuts = [(await client.get("/groupes")).status_code for _ in range(121)]
    assert statuts[:120] == [200] * 120
    assert statuts[120] == 429

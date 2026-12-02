"""Static domain knowledge used by the agent: topology and evidence thresholds.

This is *configuration of the monitored system*, not scenario ground truth: it describes which
services depend on which and what numeric levels count as anomalous. The agent still has to
discover the root cause from telemetry.
"""

from app.db.models import ServiceId

# Direct downstream dependencies per service (MVP e-commerce topology).
DEPENDENCIES: dict[ServiceId, tuple[ServiceId, ...]] = {
    ServiceId.FRONTEND: (ServiceId.API_GATEWAY,),
    ServiceId.API_GATEWAY: (
        ServiceId.ORDER_SERVICE,
        ServiceId.PAYMENT_SERVICE,
        ServiceId.INVENTORY_SERVICE,
    ),
    ServiceId.ORDER_SERVICE: (ServiceId.PAYMENT_SERVICE, ServiceId.INVENTORY_SERVICE),
    ServiceId.PAYMENT_SERVICE: (),
    ServiceId.INVENTORY_SERVICE: (),
    ServiceId.POSTGRES: (),
}

# Services that hold a PostgreSQL connection pool (candidates for pool exhaustion).
DB_BACKED_SERVICES: frozenset[ServiceId] = frozenset(
    {ServiceId.ORDER_SERVICE, ServiceId.PAYMENT_SERVICE, ServiceId.INVENTORY_SERVICE}
)

ERROR_RATE_ELEVATED = 0.05  # ratio of 5xx responses
LATENCY_P95_ELEVATED_MS = 1000.0
POOL_WAIT_SATURATED_MS = 1000.0
PG_CONNECTIONS_SATURATED = 95.0

POOL_LOG_KEYWORDS: tuple[str, ...] = (
    "queuepool",
    "connection pool",
    "pool limit",
    "connection timed out",
    "too many connections",
    "active_connections=",
)


def db_client_service(primary: ServiceId) -> ServiceId:
    """Return the service whose pool is examined when `primary` shows symptoms."""
    if primary in DB_BACKED_SERVICES:
        return primary
    return ServiceId.ORDER_SERVICE

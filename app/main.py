from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from slowapi.errors import RateLimitExceeded
import asyncio
import os
from sqlalchemy import text
from database import engine, admin_engine, Base
import models_v2  # noqa: F401 -- registers Phase 1 tables (tenants, cases, documents, ...) on Base.metadata
import models_requisitions  # noqa: F401 -- registers requisition/approval tables on Base.metadata
import models_invoices  # noqa: F401 -- registers invoice/line-item tables on Base.metadata
import models_negotiation  # noqa: F401 -- registers Teil A negotiation tables on Base.metadata
import models_sourcing  # noqa: F401 -- registers Teil B sourcing/outreach/NDA tables on Base.metadata
import models_contracts  # noqa: F401 -- registers Teil B7-B9 RFQ/offer/contract tables on Base.metadata
import models_mdc  # noqa: F401 -- registers Master Data Center (Etappe 1) tables on Base.metadata
import models_projects  # noqa: F401 -- registers Vorhaben (Customer Journey) tables on Base.metadata
import models_agents  # noqa: F401 -- registers Digitales Team (agent_runs) on Base.metadata
from routers import audit, purchase_orders, admin, export, auth, benchmark, ws, apikeys, webhooks, public, cases, policies, tenants, suppliers, chat, requisitions, invoices, negotiation, sourcing, agent_overview, mdc, mdc_analysis, mdc_ops, projects, administration, agents
from fastapi import Depends
from access import require_procurement, require_platform_admin, platform_admin_except
from routers.rfq_contracts import rfq_router, contracts_router

from ratelimit import limiter  # NX-100: Zaehler in Redis, IP aus X-Real-IP

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with admin_engine.begin() as conn:  # Teil C: create_all braucht CREATE-Rechte, die negotiatex_app bewusst nicht hat
        # Mehrere uvicorn-Worker starten parallel; ohne Sperre kollidieren ihre CREATE TYPE/TABLE.
        await conn.execute(text("SELECT pg_advisory_xact_lock(7270001)"))
        await conn.run_sync(Base.metadata.create_all)
    from services.agent_log import install_usage_hook, mark_stale_runs
    install_usage_hook()  # KI-Tokens dem laufenden Agenten-Arbeitsschritt zurechnen
    await mark_stale_runs()
    from services.autonomous_agent import start_scheduler
    scheduler = start_scheduler()
    from services.email_poller import register_negotiation_jobs
    register_negotiation_jobs(scheduler)
    from services.mdc_maintenance import register_mdc_jobs
    register_mdc_jobs(scheduler)
    # Embedding-Modell im Hintergrund vorladen, damit die erste Suche nicht wartet; blockiert den Start nicht.
    from services.mdc_embeddings import warm_up
    asyncio.get_running_loop().run_in_executor(None, warm_up)
    yield
    scheduler.shutdown(wait=False)

app = FastAPI(title="NegotiateX.ai API", version="3.0.0", lifespan=lifespan)
app.state.limiter = limiter
from ratelimit import rate_limit_handler  # noqa: E402
app.add_exception_handler(RateLimitExceeded, rate_limit_handler)  # NX-100: Meldung im Feld detail
# NX-100: Die Oberflaeche laeuft auf derselben Domain und sendet den Token im Authorization-Header (keine Cookies);
# fremde Seiten duerfen die API nicht aus dem Browser heraus aufrufen.
_CORS = [o.strip() for o in os.getenv("CORS_ORIGINS", "https://negotiatex.ai,https://www.negotiatex.ai").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_CORS, allow_credentials=False, allow_methods=["*"], allow_headers=["*"])

from prometheus_fastapi_instrumentator import Instrumentator
Instrumentator().instrument(app).expose(app, endpoint="/api/metrics", include_in_schema=False)
app.include_router(benchmark.router, prefix="/api/benchmark", tags=["Benchmark"], dependencies=[Depends(require_platform_admin)])
app.include_router(auth.router, prefix="/api/auth", tags=["Auth"])
app.include_router(audit.router, prefix="/api/audit", tags=["Audit"], dependencies=[Depends(require_platform_admin)])
app.include_router(purchase_orders.router, prefix="/api/po", tags=["Purchase Orders"], dependencies=[Depends(require_platform_admin)])
app.include_router(suppliers.router, prefix="/api/suppliers", tags=["Suppliers"],
                   dependencies=[Depends(platform_admin_except("/invite/status", "/invite/submit"))])
app.include_router(chat.router, prefix="/api/chat", tags=["Public Chat"])
app.include_router(admin.router, prefix="/api/admin", tags=["Admin"], dependencies=[Depends(require_platform_admin)])
app.include_router(export.router, prefix="/api/export", tags=["Export"], dependencies=[Depends(require_platform_admin)])
app.include_router(ws.router, prefix="/api", tags=["WebSocket"])
app.include_router(apikeys.router, prefix="/api", tags=["API Keys"])

app.include_router(webhooks.router, prefix="/api/webhooks", tags=["Webhooks"], dependencies=[Depends(require_platform_admin)])
app.include_router(public.router, prefix="/api/public", tags=["Supplier Portal"])
app.include_router(requisitions.router, prefix="/api/requisitions", tags=["Requisitions"],
                   dependencies=[Depends(platform_admin_except("/approval-status", "/approval-decide"))])
app.include_router(invoices.router, prefix="/api/invoices", tags=["Invoices"], dependencies=[Depends(require_platform_admin)])

# Phase 1 (CTO briefing 7.10.2026): data model, upload, extraction, policy
# engine, comparisons, read-only dashboard. Mounted under /api/v1 so the
# existing nginx `location /api/` proxy on negotiatex.ai already covers it
# without any nginx changes.
app.include_router(tenants.router, prefix="/api/v1", tags=["Phase 1 - Tenants"])
app.include_router(cases.router, prefix="/api/v1", tags=["Phase 1 - Cases"], dependencies=[Depends(require_procurement)])
app.include_router(policies.router, prefix="/api/v1", tags=["Phase 1 - Policies"], dependencies=[Depends(require_procurement)])
app.include_router(negotiation.router, prefix="/api/v1/negotiation", tags=["Teil A - Negotiation"], dependencies=[Depends(require_procurement)])
app.include_router(sourcing.router, prefix="/api/v1/sourcing", tags=["Teil B - Sourcing"], dependencies=[Depends(require_procurement)])
app.include_router(sourcing.public_router, prefix="/api/v1/sourcing", tags=["Teil B - Dienstleister-Selbstauskunft (oeffentlich, Token)"])
app.include_router(rfq_router, prefix="/api/v1/rfq", tags=["Teil B7-B8 - RFQ & Angebote"], dependencies=[Depends(require_procurement)])
app.include_router(contracts_router, prefix="/api/v1/contracts", tags=["Teil B9 - Vertraege"], dependencies=[Depends(require_procurement)])
app.include_router(agent_overview.router, prefix="/api/v1/agent", tags=["Arbeitsuebersicht"], dependencies=[Depends(require_procurement)])
app.include_router(projects.router, prefix="/api/v1/projects", tags=["Vorhaben (Kunden- und Arbeitsbereich)"])
app.include_router(administration.router, prefix="/api/v1", tags=["Zugang & Administration"])
app.include_router(agents.router, prefix="/api/v1/agents", tags=["Digitales Team"])
app.include_router(mdc.router, prefix="/api/v1/mdc", tags=["Master Data Center"], dependencies=[Depends(require_procurement)])
app.include_router(mdc_analysis.router, prefix="/api/v1/mdc", tags=["Master Data Center - Analyse"], dependencies=[Depends(require_procurement)])
app.include_router(mdc_ops.router, prefix="/api/v1/mdc", tags=["Master Data Center - Betrieb"], dependencies=[Depends(require_procurement)])

@app.get("/health")
async def health_root():
    return {"status": "ok", "service": "NegotiateX.ai", "version": "3.0.0"}

@app.get("/api/health")
async def health():
    return {"status": "ok", "service": "NegotiateX.ai", "version": "3.0.0"}

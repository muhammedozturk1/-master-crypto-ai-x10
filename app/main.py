"""MASTER CRYPTO AI X10 uygulama girişi."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.market import router as market_router
from app.api.routes import router
from app.api.signals import router as signals_router
from app.api.backtest import router as backtest_router
from app.engines.performance import learning_check
from app.config import get_settings
from app.database.session import configure, init_db
from app.engines.arbitrage_service import ArbitrageService
from app.engines.bot_runner import BotRunner, latest_candidates
from app.engines.calendar_service import CalendarService
from app.engines.scanner_service import scanner_loop
from app.bots.bot08_portfolio import account_state, record_snapshot
from app.database.session import session_scope
from app.exchange.bybit_public import BybitPublic
from app.bots.bot09_execution import ExecutionService
from app.config import TradingMode
from app.engines.position_monitor import PositionMonitor
from app.exchange.bybit_private import BybitPrivate
from app.execution.brokers import BybitBroker, SimBroker
from decimal import Decimal


def build_executor(settings, market):
    """Anahtar varsa Bybit (demo veya canlı), yoksa gerçek fiyatlı simülasyon.
    Canlı modda anahtar yoksa hiçbir şey çalıştırılmaz (simülasyon canlı yerine geçmez)."""
    if not settings.execution_enabled:
        return None
    fee = Decimal(str(settings.taker_fee_pct))
    if settings.bybit_api_key and settings.bybit_api_secret:
        priv = BybitPrivate(settings.bybit_api_key, settings.bybit_api_secret, settings.bybit_rest_url,
                            settings.market_type.value)
        venue = "BYBIT_DEMO" if settings.bybit_demo else "BYBIT"
        return ExecutionService(BybitBroker(priv, market, venue, fee), settings)
    if settings.mode == TradingMode.AUTONOMOUS_LIVE:
        log.error("Canlı modda API anahtarı yok: emir katmanı kapalı")
        return None
    return ExecutionService(SimBroker(market, fee, Decimal(str(settings.maker_fee_pct))), settings)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("x10")
logging.getLogger("httpx").setLevel(logging.WARNING)  # her HTTP isteğini loglama


async def equity_loop(settings, every_sec: int = 300) -> None:
    """BOT08: kasa anlık görüntüsü (zirve özkaynak ve drawdown takibi için), öğrenme kuralları
    ve UTC gün dönümünde günlük Telegram raporu."""
    from datetime import datetime, timezone
    from app.engines.performance import report
    from app.notifications import telegram as tg
    last_day = datetime.now(timezone.utc).date()
    while True:
        try:
            with session_scope() as s:
                st = account_state(s, settings.risk.starting_capital_usd, settings.mode.value)
                record_snapshot(s, st)
                learning_check(s, settings.mode.value)
                today = datetime.now(timezone.utc).date()
                if today != last_day and tg._active is not None:
                    perf = report(s, settings.mode.value, float(settings.risk.starting_capital_usd))
                    tg._active.push(tg.daily_report_text(st, perf["summary"]))
                last_day = today
        except Exception:  # noqa: BLE001
            log.exception("Kasa anlık görüntüsü alınamadı")
        await asyncio.sleep(every_sec)


BACKTEST_SUITE = [("15m", "strateji"), ("15m", "sistem"), ("1h", "strateji"), ("1h", "sistem")]


COMPARE_VARIANTS = [(75, False), (70, False), (75, True), (70, True)]
EVENING = list(range(16, 24))
# 11.12 doğrulaması: daha çok işlem, başarı oranı düşmeden mümkün mü?
# (ad, zaman dilimi, gün, kaç gün önce bitiyor, eşik, rejimler)
V1112_VARIANTS = [
    ("1h-esik70-son", "1h", 90, 0, 70, None), ("1h-esik65-son", "1h", 90, 0, 65, None),
    ("1h-esik60-son", "1h", 90, 0, 60, None),
    ("1h-esik70-onceki", "1h", 90, 90, 70, None), ("1h-esik65-onceki", "1h", 90, 90, 65, None),
    ("1h-esik60-onceki", "1h", 90, 90, 60, None),
    ("15m-temel-30g-once", "15m", 30, 30, 70, None),
    ("15m-sikisma-30g-once", "15m", 30, 30, 70, ["VOLATILITE_SIKISMASI"]),
    ("15m-temel-60g-once", "15m", 30, 60, 70, None),
    ("15m-sikisma-60g-once", "15m", 30, 60, 70, ["VOLATILITE_SIKISMASI"]),
]
# 11.12-b: aynı testler, art arda zarar / düşüş kilidi testte kapalı (kalıcı durma sonucu bozmasın);
# ayrıca 15m son 30 gün
V1112B_VARIANTS = V1112_VARIANTS + [("15m-temel-son", "15m", 30, 0, 70, None),
                                    ("15m-sikisma-son", "15m", 30, 0, 70, ["VOLATILITE_SIKISMASI"])]
FILTER_VARIANTS = [("temel", None, []), ("sikisma", ["VOLATILITE_SIKISMASI"], []),
                   ("aksamsiz", None, EVENING), ("sikisma-aksamsiz", ["VOLATILITE_SIKISMASI"], EVENING)]


async def backtest_suite(app: FastAPI, settings, delay_sec: int = 120) -> None:
    """Doğrulama paketi: her (zaman dilimi, mod) için henüz yoksa bir backtest çalıştırır, sırayla.
    15m için 30 gün, 1h için 90 gün; en likit 5 parite; kâr kilidi açık/kapalı karşılaştırmalı."""
    from app.backtesting.service import DEFAULT_BOTS, run_job
    from app.database.models import BacktestRun
    from sqlalchemy import select
    await asyncio.sleep(delay_sec)
    # 12.12: günlük göreceli güç (momentum) araştırması — 2 yıl, 24 büyük coin; önce bu çalışır
    from app.backtesting.service import run_momentum_job
    with session_scope() as s:
        done = any(r.status == "BITTI" and r.params.get("variant") == "v1212-momentum"
                   for r in s.scalars(select(BacktestRun)))
        rid = None
        if not done:
            req = {"timeframe": "1d", "days": 730, "mode": "momentum", "variant": "v1212-momentum", "auto": True}
            run = BacktestRun(params=req)
            s.add(run)
            s.flush()
            rid = run.id
    if rid:
        log.info("Momentum araştırması #%s başlatıldı", rid)
        await run_momentum_job(rid, req, app.state.market, settings)
    for tf, mode in BACKTEST_SUITE:
        symbols = [c["symbol"] for c in latest_candidates(5)]
        with session_scope() as s:
            done = {(r.params.get("timeframe"), r.params.get("mode")) for r in s.scalars(select(BacktestRun))
                    if r.status == "BITTI"}
            if (tf, mode) in done or not symbols:
                continue
            req = {"timeframe": tf, "days": 30 if tf == "15m" else 90, "symbols": symbols, "mode": mode,
                   "compare_profit_lock": True, "bots": list(DEFAULT_BOTS[tf]), "auto": True}
            run = BacktestRun(params=req)
            s.add(run)
            s.flush()
            rid = run.id
        log.info("Doğrulama backtest'i başlatıldı #%s: %s %s %s", rid, tf, mode, symbols)
        await run_job(rid, req, app.state.market, settings)
    # 09.12 doğrulaması: canlı ayarlar (eşik 70, trend_pullback kapalı) üzerine rejim / saat filtresi,
    # her biri kâr kilidiyle ve kilitsiz (compare_profit_lock); 10 parite, aynı veri
    for tf, days in (("1h", 90), ("15m", 30)):
        with session_scope() as s:
            prev = [r.params.get("symbols") for r in s.scalars(select(BacktestRun).order_by(BacktestRun.id))
                    if str(r.params.get("variant", "")).startswith("v0912") and r.params.get("timeframe") == tf]
        symbols = prev[0] if prev else [c["symbol"] for c in latest_candidates(10)]
        for name, regimes, hours in FILTER_VARIANTS:
            variant = f"v0912-{name}"
            with session_scope() as s:
                done = {(r.params.get("timeframe"), r.params.get("variant")) for r in s.scalars(select(BacktestRun))
                        if r.status == "BITTI"}
                if (tf, variant) in done or not symbols:
                    continue
                req = {"timeframe": tf, "days": days, "symbols": symbols, "mode": "sistem",
                       "compare_profit_lock": True, "bots": list(DEFAULT_BOTS[tf]), "auto": True,
                       "risk_threshold": 70, "disabled_strategies": ["trend_pullback"],
                       "allowed_regimes": regimes, "blocked_hours_local": hours, "variant": variant}
                run = BacktestRun(params=req)
                s.add(run)
                s.flush()
                rid = run.id
            log.info("Doğrulama (09.12) backtest'i #%s: %s %s", rid, tf, variant)
            await run_job(rid, req, app.state.market, settings)
    # 11.12 doğrulaması: aynı 10 parite (09.12 paketiyle aynı), kâr kilidi kapalı (canlı ayar)
    for name, tf, days, ago, th, regimes in V1112B_VARIANTS:
        variant = f"v1112b-{name}"
        with session_scope() as s:
            runs = list(s.scalars(select(BacktestRun).order_by(BacktestRun.id)))
            prev = [r.params.get("symbols") for r in runs
                    if str(r.params.get("variant", "")).startswith("v0912") and r.params.get("timeframe") == tf]
            symbols = prev[0] if prev else [c["symbol"] for c in latest_candidates(10)]
            if any(r.status == "BITTI" and r.params.get("variant") == variant for r in runs) or not symbols:
                continue
            req = {"timeframe": tf, "days": days, "end_days_ago": ago, "symbols": symbols, "mode": "sistem",
                   "compare_profit_lock": False, "bots": list(DEFAULT_BOTS[tf]), "auto": True,
                   "risk_threshold": th, "disabled_strategies": ["trend_pullback"],
                   "allowed_regimes": regimes, "variant": variant, "research_no_halt": True}
            run = BacktestRun(params=req)
            s.add(run)
            s.flush()
            rid = run.id
        log.info("Doğrulama (11.12) backtest'i #%s: %s", rid, variant)
        await run_job(rid, req, app.state.market, settings)
    # 11.12-c: Kural 4 hazırlığı — her strateji tek başına (strateji modu, sabit 1 $ risk), son 1 yılın 4 çeyreği;
    # hangi strateji çeyrekler arasında tutarlı kazandırıyor?
    # 11.12-d: yeni yatay piyasa stratejisi dahil, üst ZD trend onayı yok / var, aynı 4 çeyrek
    jobs = [(f"v1112c-1h-strateji-{a}g-once", a, False) for a in (0, 90, 180, 270)] + \
           [(f"v1112d-1h-{'htf' if h else 'tum'}-{a}g-once", a, h) for h in (False, True) for a in (0, 90, 180, 270)]
    # 11.12-e: gevşetilmiş yatay dönüş + 4s rejim ayrımı (4s ADX≥25: trend sinyalleri yön onaylı; <25: yatay dönüş)
    jobs = [(v, a, h, None) for v, a, h in jobs] + \
           [(f"v1112e-1h-rejim-{a}g-once", a, True, 25.0) for a in (0, 90, 180, 270)]
    for variant, ago, htf_align, adx_min in jobs:
        with session_scope() as s:
            runs = list(s.scalars(select(BacktestRun).order_by(BacktestRun.id)))
            prev = [r.params.get("symbols") for r in runs
                    if str(r.params.get("variant", "")).startswith("v0912") and r.params.get("timeframe") == "1h"]
            symbols = prev[0] if prev else [c["symbol"] for c in latest_candidates(10)]
            if any(r.status == "BITTI" and r.params.get("variant") == variant for r in runs) or not symbols:
                continue
            req = {"timeframe": "1h", "days": 90, "end_days_ago": ago, "symbols": symbols, "mode": "strateji",
                   "compare_profit_lock": False, "bots": list(DEFAULT_BOTS["1h"]), "auto": True,
                   "variant": variant, "research_no_halt": True, "require_htf_align": htf_align,
                   "htf_adx_min": adx_min}
            run = BacktestRun(params=req)
            s.add(run)
            s.flush()
            rid = run.id
        log.info("Strateji çeyrek analizi #%s: %s", rid, variant)
        await run_job(rid, req, app.state.market, settings)
    # Ayar karşılaştırması (26.11): risk eşiği 75/70 × kısmi kâr kapalı/açık, sistem modu, aynı pariteler
    for tf in ("1h", "15m"):
        with session_scope() as s:   # yarıda kaldıysa aynı paritelerle devam: karşılaştırma adil kalsın
            prev = [r.params.get("symbols") for r in s.scalars(select(BacktestRun).order_by(BacktestRun.id))
                    if r.params.get("variant") and r.params.get("timeframe") == tf]
        symbols = prev[0] if prev else [c["symbol"] for c in latest_candidates(5)]
        for th, partial in COMPARE_VARIANTS:
            variant = f"esik{th}-{'kismi' if partial else 'tam'}"
            with session_scope() as s:
                done = {(r.params.get("timeframe"), r.params.get("variant")) for r in s.scalars(select(BacktestRun))
                        if r.status == "BITTI"}
                if (tf, variant) in done or not symbols:
                    continue
                req = {"timeframe": tf, "days": 30 if tf == "15m" else 90, "symbols": symbols, "mode": "sistem",
                       "compare_profit_lock": False, "bots": list(DEFAULT_BOTS[tf]), "auto": True,
                       "risk_threshold": th, "partial_tp": partial, "variant": variant}
                run = BacktestRun(params=req)
                s.add(run)
                s.flush()
                rid = run.id
            log.info("Karşılaştırma backtest'i #%s: %s %s", rid, tf, variant)
            await run_job(rid, req, app.state.market, settings)


def startup_event(s) -> str:
    """Telegram'ı açılış mesajına boğmamak için: son 1 saatte açılış yoksa 'sistem_basladi';
    sık yeniden başlama varsa saatte bir uyarı; aksi halde sessiz kayıt (08.12: 17 dk'da bir
    yeniden başlama her seferinde mesaj attı)."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.database.models import AuditLog
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    recent = list(s.scalars(select(AuditLog.event).where(AuditLog.created_at >= since,
              AuditLog.event.in_(("sistem_basladi", "sistem_basladi_sessiz", "sik_yeniden_baslama")))))
    if not recent:
        return "sistem_basladi"
    if len(recent) >= 2 and "sik_yeniden_baslama" not in recent:
        return "sik_yeniden_baslama"
    return "sistem_basladi_sessiz"


async def check_key_permissions(private) -> dict:
    """API anahtarı işlem yetkisini açılışta denetler. İşlem yetkisi yoksa veya para çekme yetkisi
    VARSA emir katmanı kapatılır (ok=False). Yetki sorgusu yanıtlanamazsa engellemez (ok=None)."""
    try:
        info = await private.api_key_info()
    except Exception as exc:  # noqa: BLE001
        log.warning("API anahtarı yetkileri sorgulanamadı: %s", exc)
        return {"ok": None, "problem": f"yetki sorgulanamadı: {str(exc)[:160]}"}
    problems = []
    if not info["can_trade"]:
        problems.append("anahtarda işlem yetkisi yok (Bybit API ayarında Read-Write ve "
                        "Contract/Derivatives: Orders + Positions işaretlenmeli)")
    if info["withdraw"]:
        problems.append("anahtarda PARA ÇEKME yetkisi var; güvenlik için kaldırılmalı")
    if problems:
        log.error("API anahtarı uygun değil, emir katmanı KAPALI: %s", "; ".join(problems))
        with session_scope() as s:
            from app.database.models import AuditLog
            s.add(AuditLog(event="anahtar_yetkisi_eksik", actor="BOT09",
                           detail={"problems": problems, "permissions": info["permissions"]}))
        return {"ok": False, "problem": "; ".join(problems)}
    log.info("API anahtarı yetkileri uygun: işlem var, para çekme yok")
    return {"ok": True, "problem": None}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    app.state.key_check = {"ok": None, "problem": "emir katmanı anahtarla çalışmıyor"}
    configure(settings.sqlalchemy_url)
    init_db()
    with session_scope() as s:  # yeniden başlatmada yarım kalan backtest'ler sonsuza dek "çalışıyor" kalmasın
        from datetime import datetime, timezone
        from app.database.models import BacktestRun
        from sqlalchemy import select
        for r in s.scalars(select(BacktestRun).where(BacktestRun.status == "CALISIYOR")):
            r.status, r.error, r.finished_at = "HATA", "sunucu yeniden başladığı için kesildi", datetime.now(timezone.utc)
    app.state.market = getattr(app.state, "market", None) or BybitPublic(category=settings.market_type.value)
    app.state.calendar = CalendarService() if settings.calendar_enabled else None
    app.state.arbitrage = ArbitrageService(
        symbols_provider=lambda: [c["symbol"] for c in latest_candidates(10)] or ["BTCUSDT", "ETHUSDT"],
    ) if settings.arbitrage_enabled else None
    providers = {}
    if app.state.calendar:
        providers["calendar"] = lambda: app.state.calendar.state
    if app.state.arbitrage:
        providers["arbitrage"] = lambda: app.state.arbitrage.state
    app.state.execution = build_executor(settings, app.state.market)
    if app.state.execution and hasattr(app.state.execution.b, "p"):
        # Anahtarı doğrula: geçersizse simülasyona DÜŞÜLMEZ, emir katmanı kapatılır
        try:
            bal = await app.state.execution.b.p.wallet_balance()
            log.info("Bybit %s bağlantısı doğrulandı: toplam özkaynak %s USD (sistem kendi 200 USD kasasıyla boyutlar)",
                     app.state.execution.venue, bal.get("total_equity"))
            app.state.key_check = await check_key_permissions(app.state.execution.b.p)
        except Exception as exc:  # noqa: BLE001
            log.error("Bybit API anahtarı doğrulanamadı, emir katmanı KAPALI: %s", exc)
            with session_scope() as s:
                from app.database.models import AuditLog
                s.add(AuditLog(event="anahtar_dogrulanamadi", actor="BOT09", detail={"error": str(exc)[:300]}))
            await app.state.execution.b.p.close()
            app.state.execution = None
    if app.state.execution and app.state.key_check.get("ok") is False:
        await app.state.execution.b.p.close()
        app.state.execution = None
    if app.state.execution:
        try:
            rec = await app.state.execution.recover_pending()
            if rec:
                log.warning("Açılışta bekleyen giriş emirleri işlendi: %s", rec)
        except Exception:  # noqa: BLE001
            log.exception("Bekleyen emir kurtarma hatası")
    from app.notifications.telegram import TelegramNotifier, install
    app.state.notifier = (TelegramNotifier(settings.telegram_bot_token, settings.telegram_chat_id)
                          if settings.telegram_bot_token and settings.telegram_chat_id else None)
    install(app.state.notifier)
    app.state.monitor = PositionMonitor(app.state.execution, settings.monitor_interval_sec) if app.state.execution else None
    from app.engines.footprint import FootprintCollector
    app.state.footprint = FootprintCollector(
        category=settings.market_type.value,
        symbols_fn=lambda: [c["symbol"] for c in latest_candidates(settings.scan_top_n)],
    ) if settings.runner_enabled and settings.footprint_enabled else None
    app.state.runner = (BotRunner(app.state.market, settings, providers, app.state.execution, app.state.footprint)
                        if settings.runner_enabled else None)

    tasks = []
    if settings.scanner_enabled:
        tasks.append(asyncio.create_task(scanner_loop(app.state.market, settings)))
    if app.state.calendar:
        tasks.append(asyncio.create_task(app.state.calendar.loop()))
    if app.state.arbitrage:
        tasks.append(asyncio.create_task(app.state.arbitrage.loop()))
    if app.state.footprint:
        tasks.append(asyncio.create_task(app.state.footprint.loop()))
    if app.state.runner:
        tasks.append(asyncio.create_task(app.state.runner.loop()))
        tasks.append(asyncio.create_task(equity_loop(settings)))
    if app.state.monitor:
        tasks.append(asyncio.create_task(app.state.monitor.loop()))
    if settings.runner_enabled:
        tasks.append(asyncio.create_task(backtest_suite(app, settings)))
    if app.state.notifier:
        tasks.append(asyncio.create_task(app.state.notifier.loop()))
    with session_scope() as s:
        from app.database.models import AuditLog
        s.add(AuditLog(event=startup_event(s), actor="system", detail={
            "venue": app.state.execution.venue if app.state.execution else "kapalı", "reason": settings.mode.value}))
    log.info("Başlatıldı: mod=%s borsa=%s demo=%s tarayıcı=%s bot_döngüsü=%s takvim=%s arbitraj=%s yürütme=%s telegram=%s",
             settings.mode.value, settings.exchange, settings.bybit_demo, settings.scanner_enabled,
             settings.runner_enabled, settings.calendar_enabled, settings.arbitrage_enabled,
             app.state.execution.venue if app.state.execution else "kapalı", "açık" if app.state.notifier else "kapalı")
    if not settings.dashboard_token:
        log.warning("DASHBOARD_TOKEN ayarlı değil: okuma uçları herkese açık, yazma uçları kapalı")
    yield
    for t in tasks:
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
    install(None)
    for svc in (app.state.calendar, app.state.arbitrage, app.state.notifier):
        if svc:
            await svc.close()
    await app.state.market.close()
    if app.state.execution and hasattr(app.state.execution.b, "p"):
        await app.state.execution.b.p.close()
    app.state.market = app.state.runner = app.state.calendar = app.state.arbitrage = None
    app.state.execution = app.state.monitor = None
    log.info("Durduruldu")


app = FastAPI(title="MASTER CRYPTO AI X10", version="0.5.0", lifespan=lifespan)

PUBLIC_PATHS = {"/", "/panel", "/health", "/login", "/logout", "/openapi.json", "/favicon.ico", "/static/lwc.js"}


@app.middleware("http")
async def dashboard_auth(request, call_next):
    """Şartname 25: panel kimlik doğrulaması. DASHBOARD_TOKEN ayarlıysa panel sayfası, /health,
    giriş ve API belgesi dışındaki her uç anahtar ister (X-Dashboard-Token başlığı veya panel çerezi)."""
    import hmac
    from fastapi.responses import JSONResponse
    from app.api.routes import TOKEN_COOKIE
    token = get_settings().dashboard_token
    path = request.url.path
    if token and path not in PUBLIC_PATHS and not path.startswith("/docs"):
        given = request.headers.get("x-dashboard-token") or request.cookies.get(TOKEN_COOKIE, "")
        if not hmac.compare_digest(given, token):
            return JSONResponse({"detail": "Erişim anahtarı gerekli: panelden giriş yapın"}, status_code=401)
    return await call_next(request)


@app.post("/login")
async def login(body: dict):
    import hmac
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse
    from app.api.routes import TOKEN_COOKIE
    token = get_settings().dashboard_token
    given = str(body.get("token", ""))
    if not token or not hmac.compare_digest(given, token):
        raise HTTPException(401, "Geçersiz erişim anahtarı")
    r = JSONResponse({"ok": True})
    r.set_cookie(TOKEN_COOKIE, given, max_age=7 * 86400, httponly=True, secure=True, samesite="strict")
    return r


@app.post("/logout")
async def logout():
    from fastapi.responses import JSONResponse
    from app.api.routes import TOKEN_COOKIE
    r = JSONResponse({"ok": True})
    r.delete_cookie(TOKEN_COOKIE)
    return r


@app.get("/static/lwc.js", include_in_schema=False)
async def lwc_js():
    """TradingView Lightweight Charts v4.2.3 (Apache-2.0), kendi sunucumuzdan: dış betik yüklenmez."""
    from pathlib import Path
    from fastapi.responses import Response
    return Response((Path(__file__).parent / "web" / "vendor" / "lwc.js").read_bytes(),
                    media_type="application/javascript", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/", include_in_schema=False)
@app.get("/panel", include_in_schema=False)
async def panel():
    from pathlib import Path
    from fastapi.responses import HTMLResponse
    return HTMLResponse((Path(__file__).parent / "web" / "panel.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; connect-src 'self'"})
app.include_router(router)
app.include_router(market_router)
app.include_router(signals_router)
app.include_router(backtest_router)

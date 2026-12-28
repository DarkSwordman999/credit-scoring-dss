"""Capture a real local demo UI. Never opens a production database or sends external requests."""
from __future__ import annotations

import argparse
import io
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "creditdss"
PREFIX = PACKAGE.upper() + "_"


def login(page, base, user):
    page.goto(base + "/")
    page.evaluate("localStorage.clear()")
    page.goto(base + "/")
    page.fill("#login", user)
    page.fill("#password", "demo")
    page.click("button[type=submit]")
    page.wait_for_selector(".ant-layout-sider", timeout=20000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--browser", default=os.environ.get("E2E_BROWSER_PATH"))
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "screenshots")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    static = ROOT / "backend" / PACKAGE / "static" / "index.html"
    if not static.is_file():
        raise SystemExit("Build frontend first: npm ci && npm run build")
    with tempfile.TemporaryDirectory(prefix=PACKAGE+"-capture-") as directory:
        # Force isolated SQLite, disable external integrations and background jobs.
        data = Path(directory)
        env = {k:v for k,v in os.environ.items() if not k.startswith(PREFIX)}
        env.update({PREFIX+"DATA_DIR":str(data), PREFIX+"DATABASE_URL":"sqlite:///"+(data/"demo.sqlite").as_posix(),
                    PREFIX+"ENVIRONMENT":"development", PREFIX+"SCHEDULER_ENABLED":"false",
                    PREFIX+"RATE_LIMIT_ENABLED":"false", PREFIX+"RATE_LIMIT_REDIS_URL":"",
                    PREFIX+"SECRET_KEY":"", PREFIX+"SCORING_URL":"", PREFIX+"LDAP_URL":"",
                    PREFIX+"SMTP_HOST":"", PREFIX+"SHOP_WEBHOOK_URL":"", PREFIX+"WEATHER_ENABLED":"false",
                    PREFIX+"FORECAST_WORKERS":"1"})
        prep = 'from creditdss import db,migrate\nfrom creditdss.demo import generate\nmigrate.upgrade()\nwith db.session() as s: generate(s,months=20,per_day=3,log=lambda m:None)\n'
        subprocess.run([sys.executable,"-c",prep],cwd=ROOT/"backend",env=env,check=True,timeout=600)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        base=f"http://127.0.0.1:{port}"
        with (data/"server.log").open("w") as log:
            proc=subprocess.Popen([sys.executable,"-m","uvicorn",PACKAGE+".main:app",
                                   "--host","127.0.0.1","--port",str(port),"--no-access-log"],
                                   cwd=ROOT/"backend",env=env,stdout=log,stderr=log)
            try:
                for _ in range(120):
                    try:
                        if httpx.get(base+"/api/health",trust_env=False,timeout=2).status_code==200:
                            break
                    except httpx.HTTPError:
                        time.sleep(.2)
                else:
                    raise RuntimeError("local demo API did not become ready")
                with sync_playwright() as pw:
                    browser=pw.chromium.launch(executable_path=args.browser,headless=True)
                    context=browser.new_context(viewport={"width":1440,"height":900},locale="ru-RU")
                    page=context.new_page()
                    # Block any network destinations outside the isolated demo service.
                    page.route("**/*",lambda route: route.continue_() if route.request.url.startswith(base+"/") else route.abort())
                    errors=[]
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    frames=[]; durations=[]
                    def capture(name, duration=2400):
                        page.wait_for_timeout(500)
                        raw=page.screenshot(animations="disabled")
                        (args.output/(name+".png")).write_bytes(raw)
                        frames.append(Image.open(io.BytesIO(raw)).convert("RGB"))
                        durations.append(duration)
                    login(page,base,"head")
                    page.wait_for_selector("text=Последние решения")
                    capture("latest-dashboard",2600)
                    page.goto(base+"/applications")
                    page.locator("table a[href^='/applications/']").first.wait_for()
                    capture("latest-registry",2600)
                    # New application is created only in the isolated demo DB.
                    login(page,base,"officer")
                    page.click("text=Новая заявка")
                    page.get_by_label("Серия паспорта").fill("7099")
                    page.get_by_label("Номер", exact=True).fill("123981")
                    page.get_by_label("Фамилия").fill("Демонстрационный")
                    page.get_by_label("Имя", exact=True).fill("Клиент")
                    page.get_by_label("Отчество").fill("Тестович")
                    page.get_by_label("Дата рождения").fill("15.03.1985")
                    page.keyboard.press("Enter")
                    page.get_by_label("Дата выдачи").fill("15.03.2015")
                    page.keyboard.press("Enter")
                    page.get_by_label("Адрес регистрации").fill("г. Тула")
                    page.get_by_label("Работодатель").fill("Демо-предприятие")
                    page.get_by_label("Должность").fill("Инженер")
                    page.get_by_label("Телефон").fill("+7 900 000-00-00")
                    page.get_by_label("Подтверждённый доход, руб./мес.").fill("150000")
                    page.get_by_label("Стаж, мес.").fill("72")
                    page.get_by_label("Кредитный продукт",exact=True).click()
                    page.locator(".ant-select-dropdown:visible .ant-select-item-option",has_text="Потребительский кредит").first.click()
                    page.get_by_label("Сумма, руб.").fill("200000")
                    page.get_by_label("Срок, мес.").fill("36")
                    capture("latest-application",2400)
                    page.click("button:has-text('Зарегистрировать заявку')")
                    page.wait_for_selector("text=Вероятность дефолта")
                    page.get_by_text("Оценка кредитоспособности",exact=False).first.scroll_into_view_if_needed()
                    capture("latest-score",3500)
                    login(page,base,"head")
                    page.click("text=Журнал аудита")
                    page.wait_for_selector("text=Записи журнала не изменяются")
                    capture("latest-audit",2200)
                    if errors:
                        raise AssertionError(errors)
                    frames[0].save(args.output/'creditdss-demo.gif',save_all=True,append_images=frames[1:],
                                   duration=durations,loop=0,optimize=True,disposal=2)
                    browser.close()
            finally:
                proc.terminate()
                proc.wait(timeout=15)


if __name__=="__main__":
    main()

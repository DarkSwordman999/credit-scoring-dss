"""Сквозные тесты интерфейса (Playwright): основные варианты использования ПР 7-8 в браузере.

Запуск: pytest tests_e2e (нужны собранный интерфейс в creditdss/static и `playwright install chromium`;
E2E_CHANNEL=msedge — запуск в установленном Edge). Сервер поднимается на временной БД с демо-данными."""
import os
from datetime import date, timedelta
import socket
import subprocess
import sys
import time

import httpx
import pytest

pw = pytest.importorskip("playwright.sync_api")
STATIC = os.path.join(os.path.dirname(__file__), "..", "creditdss", "static", "index.html")
pytestmark = pytest.mark.skipif(not os.path.exists(STATIC), reason="интерфейс не собран (npm run build)")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    data = tmp_path_factory.mktemp("e2e")
    env = dict(os.environ, CREDITDSS_DATA_DIR=str(data), CREDITDSS_SCHEDULER_ENABLED="false", PYTHONIOENCODING="utf-8")
    env["CREDITDSS_RATE_LIMIT_ENABLED"] = "false"  # functional browser suite; limiter tested separately
    prep = ("from creditdss import db, migrate\n"
            "from creditdss.demo import generate\n"
            "migrate.upgrade()\n"
            "s = db.session()\n"
            "generate(s, months=20, per_day=3, log=lambda m: None)\n")
    subprocess.run([sys.executable, "-c", prep], env=env, check=True, timeout=600)
    port = _free_port()
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "creditdss.main:app", "--port", str(port)], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(base + "/api/health", trust_env=False).status_code == 200:
                break
        except httpx.HTTPError:
            time.sleep(0.2)
    yield base
    proc.terminate()
    proc.wait(10)


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        channel = os.environ.get("E2E_CHANNEL")
        b = p.chromium.launch(executable_path=os.environ["E2E_BROWSER_PATH"]) if os.environ.get("E2E_BROWSER_PATH") else (p.chromium.launch(channel=channel) if channel else p.chromium.launch())
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, locale="ru-RU")
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    yield pg
    ctx.close()
    assert not errors, errors


def login(page, base, user, password="demo"):
    page.goto(base + "/")
    page.evaluate("localStorage.clear()")
    page.goto(base + "/")
    page.fill("#login", user)
    page.fill("#password", password)
    page.click("button[type=submit]")
    page.wait_for_selector("text=Здравствуйте")


def pick(page, label, option):
    page.get_by_label(label, exact=True).click()
    page.locator(".ant-select-dropdown:visible .ant-select-item-option", has_text=option).first.click()


def fill_new(page, number="123987", consent=True):
    page.click("text=Новая заявка")
    page.get_by_label("Серия паспорта").fill("7099")
    page.get_by_label("Номер", exact=True).fill(number)
    page.get_by_label("Фамилия").fill("Проверкин")
    page.get_by_label("Имя", exact=True).fill("Тест")
    page.get_by_label("Отчество").fill("Тестович")
    page.get_by_label("Дата рождения").fill("15.03.1985")
    page.keyboard.press("Enter")
    page.get_by_label("Дата выдачи").fill("15.03.2015")
    page.keyboard.press("Enter")
    page.get_by_label("Адрес регистрации").fill("г. Тула")
    page.get_by_label("Работодатель").fill("ООО Ромашка")
    page.get_by_label("Должность").fill("Инженер")
    page.get_by_label("Телефон").fill("+7 900 111-22-33")
    page.get_by_label("Подтверждённый доход, руб./мес.").fill("150000")
    page.get_by_label("Стаж, мес.").fill("72")
    pick(page, "Кредитный продукт", "Потребительский кредит")
    page.get_by_label("Сумма, руб.").fill("200000")
    page.get_by_label("Срок, мес.").fill("36")
    pd = page.get_by_label("Согласие на обработку персональных данных (152-ФЗ)")
    bki = page.get_by_label("Согласие на запрос кредитного отчёта в БКИ (218-ФЗ)")
    assert not pd.is_checked() and not bki.is_checked()
    if consent:
        page.get_by_text("Срок по умолчанию:", exact=False).wait_for()
        pd.check()
        bki.check()


def test_register_decide_issue(server, page):
    """Специалист регистрирует заявку, андеррайтер одобряет, специалист фиксирует выдачу."""
    login(page, server, "officer")
    fill_new(page)
    page.click("button:has-text('Зарегистрировать заявку')")
    page.wait_for_selector("text=Оценка кредитоспособности")
    number = page.locator("h3").first.inner_text().replace("Заявка ", "").strip()
    assert number.startswith("КЗ-")
    page.wait_for_selector("text=Вероятность дефолта")

    login(page, server, "underwriter")
    page.goto(server + "/applications")
    page.get_by_placeholder("Номер, фамилия или номер паспорта").fill(number)
    page.keyboard.press("Enter")
    page.click(f"a:has-text('{number}')")
    page.wait_for_selector("text=Факторы, повлиявшие на оценку")
    assert page.get_by_text("Ячейка", exact=False).first.is_visible()
    assert "Сохранено при оценке" in page.locator("body").inner_text()
    page.click("button:has-text('Принять решение')")
    dialog = page.locator(".ant-modal")
    dialog.get_by_label("Одобрить", exact=True).check()
    dialog.get_by_label("Сумма, руб.").fill("200000")
    dialog.get_by_label("Ставка, %").fill("19.9")
    comment = dialog.get_by_label("Комментарий", exact=False)
    comment.fill("Стабильный доход, длинная положительная кредитная история")
    page.click("button:has-text('Сохранить решение')")
    page.wait_for_selector(".ant-tag:has-text('Одобрена')")

    login(page, server, "officer")
    page.goto(server + "/applications")
    page.get_by_placeholder("Номер, фамилия или номер паспорта").fill(number)
    page.keyboard.press("Enter")
    page.click(f"a:has-text('{number}')")
    page.click("button:has-text('Кредит выдан')")
    page.click(".ant-popconfirm button:has-text('OK')")
    page.wait_for_selector("text=Кредитный договор")


def test_validation_errors_shown(server, page):
    login(page, server, "officer")
    page.click("text=Новая заявка")
    page.get_by_label("Серия паспорта").fill("7098")
    page.get_by_label("Номер", exact=True).fill("555555")
    page.get_by_label("Фамилия").fill("Безсогласий")
    page.get_by_label("Имя", exact=True).fill("Иван")
    page.get_by_label("Дата рождения").fill("01.01.1990")
    page.keyboard.press("Enter")
    page.get_by_label("Подтверждённый доход, руб./мес.").fill("80000")
    pick(page, "Кредитный продукт", "Потребительский кредит")
    page.get_by_label("Сумма, руб.").fill("100000")
    page.get_by_label("Согласие на обработку персональных данных (152-ФЗ)").uncheck()
    page.click("button:has-text('Зарегистрировать заявку')")
    page.wait_for_selector("text=Заявку нельзя зарегистрировать")
    assert page.locator("text=нет действующего согласия на обработку персональных данных").count() == 1


def test_methodology_and_reports(server, page):
    login(page, server, "analyst")
    page.click("text=Методика оценки")
    page.wait_for_selector("text=Действует версия 1")
    page.click("text=Мониторинг (С-15)")
    page.wait_for_selector("text=Оповещения")
    page.click("text=Отчёты")
    page.click("button:has-text('Сформировать')")
    page.wait_for_selector("text=Уровень одобрения по классам риска")


def test_committee_queue_and_audit(server, page):
    login(page, server, "head")
    page.wait_for_selector("text=Кредитный комитет")
    page.click("text=Журнал аудита")
    page.wait_for_selector("text=Записи журнала защищены триггерами СУБД")
    checkbox = page.get_by_role("checkbox", name="Полные данные")
    assert checkbox.is_visible() and not checkbox.is_checked()
    checkbox.check()
    assert checkbox.is_checked()


def test_admin(server, page):
    login(page, server, "admin", "admin")
    page.click("text=Администрирование")
    page.wait_for_selector("text=Лимит полномочий")
    page.click("text=Резервные копии")
    page.click("button:has-text('Создать копию БД')")
    page.wait_for_selector("text=creditdss-")


def test_registry_portfolio_and_tables(server, page):
    """Руководитель: реестр заёмщиков → карточка клиента → кредитный портфель → таблицы БД."""
    login(page, server, "head")
    page.wait_for_selector("text=Последние решения")
    page.click("aside >> text=Заёмщики")
    page.check("text=Только с кредитами")
    page.locator("table a[href^='/clients/']").first.click()
    page.wait_for_selector("text=Заявки клиента")
    page.wait_for_selector("text=Кредиты клиента")
    page.click("aside >> text=Кредитный портфель")
    page.wait_for_selector("text=Качество портфеля по классам риска")
    page.click("aside >> text=Таблицы БД")
    page.wait_for_selector("text=Таблицы базы данных")
    page.locator("li:has-text('loans')").first.click()
    page.wait_for_selector("th:has-text('contract_number')")


def test_admin_demo_users_login_as(server, page):
    """Администратор видит демо-пользователей и входит под ролью руководителя."""
    login(page, server, "admin", "admin")
    page.wait_for_selector("text=пользователи демонстрационной базы")
    page.locator("tr:has-text('Руководитель') >> text=Войти под этой ролью").click()
    page.wait_for_selector("text=Последние решения")


def test_model_comparison_modes(server, page):
    login(page, server, "analyst")
    page.get_by_text("Режимы и сравнение", exact=True).click()
    page.get_by_text("Сравнение на реальных данных ODS", exact=True).wait_for()
    page.get_by_text("Не подключён", exact=True).wait_for()
    page.get_by_text("Базовая редакция", exact=True).wait_for()

def test_passport_out_of_order(server, page):
    # Simulate transport which cannot cancel a completed remote lookup.
    page.add_init_script("""(() => {
        const original = window.fetch;
        window.fetch = (url, opts) => original(url,
            String(url).includes('/clients/search?') ? {...opts, signal: undefined} : opts);
    })()""")
    login(page, server, "officer")
    held = []
    def answer(route):
        number = "777001" if "777001" in route.request.url else "777002"
        surname = "Первый" if number == "777001" else "Второй"
        payload = {"client": {"id": 1, "last_name": surname, "first_name": surname,
            "middle_name": "", "birth_date": "1980-01-01", "passport_series": "7099",
            "passport_number": number, "passport_issued": "2015-01-01", "citizenship": "РФ",
            "reg_address": "", "phone": "", "email": ""},
            "applications": [{"id": 1, "number": "КЗ-ТЕСТ"}]}
        if number == "777001":
            held.append((route, payload))
        else:
            route.fulfill(json=payload)
    page.route("**/api/applications/clients/search?*", answer)
    page.click("text=Новая заявка")
    page.get_by_label("Серия паспорта").fill("7099")
    number = page.get_by_label("Номер", exact=True)
    number.fill("777001")
    with page.expect_request(lambda r: "clients/search?" in r.url and "777001" in r.url):
        number.press("Tab")
    number.fill("777002")
    number.press("Tab")
    pw.expect(page.get_by_label("Фамилия")).to_have_value("Второй")
    assert len(held) == 1
    with page.expect_response(lambda r: "clients/search?" in r.url and "777001" in r.url):
        held[0][0].fulfill(json=held[0][1])
    page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    pw.expect(page.get_by_label("Фамилия")).to_have_value("Второй")
    number.fill("777009")
    pw.expect(page.get_by_label("Фамилия")).to_have_value("")


def test_lost_create_exact_retry(server, page):
    login(page, server, "officer")
    fill_new(page, "777003")
    held = []
    requests = []
    def capture(route):
        if route.request.method != "POST":
            route.continue_()
            return
        requests.append((route.request.headers["idempotency-key"], route.request.post_data_json))
        if len(requests) == 1:
            response = route.fetch()
            assert response.ok
            held.append((route, response.json()))
        else:
            route.continue_()
    page.route("**/api/applications", capture)
    save = page.get_by_role("button", name="Сохранить черновик")
    register = page.get_by_role("button", name="Зарегистрировать заявку")
    save.focus()
    with page.expect_request(lambda r: r.url.endswith('/api/applications') and r.method == 'POST'):
        save.press("Enter")
    pw.expect(save).to_be_disabled()
    pw.expect(register).to_be_disabled()
    assert len(held) == 1
    held[0][0].abort()
    retry = page.get_by_role("button", name="Повторить сохранение")
    pw.expect(retry).to_be_enabled()
    pw.expect(page.get_by_label("Фамилия")).to_be_disabled()
    retry.focus()
    retry.press("Enter")
    card_id = held[0][1]["id"]
    page.wait_for_url(f"{server}/applications/{card_id}")
    assert len(requests) == 2 and requests[0] == requests[1]
    token = page.evaluate("localStorage.getItem('creditdss.token')")
    result = httpx.get(server + "/api/applications/clients/search",
        params={"passport_series": "7099", "passport_number": "777003"},
        headers={"Authorization": f"Bearer {token}"}, trust_env=False).json()
    assert [app["id"] for app in result["applications"]] == [card_id]


def test_lost_register_is_not_replayed(server, page):
    # Real backend forced into collecting; abort after successful commit.
    admin_token = httpx.post(server + "/api/auth/token", data={"username": "admin", "password": "admin"}, trust_env=False).json()["access_token"]
    headers = {"Authorization": f"Bearer {admin_token}"}
    settings_url = server + "/api/admin/settings"
    original = httpx.get(settings_url, headers=headers, trust_env=False).json()["values"]["bki_demo_failure_rate"]
    try:
        assert httpx.put(settings_url, headers=headers, json={"bki_demo_failure_rate": 1.0}, trust_env=False).is_success
        login(page, server, "officer")
        fill_new(page, "777004")
        responses = []
        def lost(route):
            response = route.fetch()
            assert response.ok
            responses.append(response.json())
            route.abort()
        page.route("**/api/applications/*/register", lost)
        page.get_by_role("button", name="Зарегистрировать заявку").click()
        page.get_by_text("Сбор данных не завершён", exact=True).wait_for()
        assert len(responses) == 1 and responses[0]["status"] == "collecting"
        assert not page.get_by_text("Заявка зарегистрирована, данные собраны и оценены", exact=True).is_visible()
        assert page.url.endswith(f"/applications/{responses[0]['id']}")
    finally:
        assert httpx.put(settings_url, headers=headers, json={"bki_demo_failure_rate": original}, trust_env=False).is_success


def test_consent_dates_independent_after_edit(server, page):
    login(page, server, "officer")
    fill_new(page, "777005")
    labels = ["ПДн: дата подписания", "ПДн: действительно до", "БКИ: дата подписания", "БКИ: действительно до"]
    values = [date.today() + timedelta(days=n) for n in (-5, 95, -2, 45)]
    for label, value in zip(labels, values):
        page.get_by_label(label, exact=True).fill(value.strftime("%d.%m.%Y"))
        page.keyboard.press("Enter")
    page.get_by_role("button", name="Сохранить черновик").click()
    page.get_by_text("Изменить", exact=True).click()
    for label, value in zip(labels, values):
        pw.expect(page.get_by_label(label, exact=True)).to_have_value(value.strftime("%d.%m.%Y"))
    page.get_by_role("button", name="Сохранить черновик").click()
    page.wait_for_url(lambda url: url.endswith("/edit") is False and "/applications/" in url)
    token = page.evaluate("localStorage.getItem('creditdss.token')")
    card = httpx.get(page.url.replace("/applications/", "/api/applications/"), headers={"Authorization": f"Bearer {token}"}, trust_env=False).json()
    assert {c["kind"]: (c["signed_at"], c["valid_until"]) for c in card["consents"]} == {
        "pd": (values[0].isoformat(), values[1].isoformat()), "bki": (values[2].isoformat(), values[3].isoformat())}

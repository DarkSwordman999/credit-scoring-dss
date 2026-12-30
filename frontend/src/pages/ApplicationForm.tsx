import { useEffect, useRef, useState } from "react";
import { Alert, App, Button, Card, Checkbox, Col, DatePicker, Form, Input, InputNumber, Popconfirm, Row, Select, Skeleton, Space,
  Typography } from "antd";
import dayjs from "dayjs";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { api, ApiError } from "../api";
import { iso, money } from "../format";
import type { ApplicationFormValues, ApplicationInput, ClientInput, ClientLookup, ConsentInput, ConsentKind, EditableApplicationCard } from "../applicationTypes";
import { useDictionaries, useProducts } from "../hooks";

const errorMessage = (error: unknown) => error instanceof Error ? error.message : "Не удалось выполнить запрос";

function validationErrors(error: unknown): string[] {
  if (!(error instanceof ApiError) || !error.data || typeof error.data !== "object" || !("errors" in error.data) || !Array.isArray(error.data.errors)) return [];
  return error.data.errors.filter((value: unknown): value is string => typeof value === "string");
}

function clientFields(c: ClientInput): ApplicationFormValues["client"] {
  // Select input fields explicitly; never echo read-only fields from lookup/card.
  return {
    last_name: c.last_name, first_name: c.first_name, middle_name: c.middle_name,
    birth_date: dayjs(c.birth_date), passport_series: c.passport_series, passport_number: c.passport_number,
    passport_issued: c.passport_issued ? dayjs(c.passport_issued) : null,
    citizenship: c.citizenship, reg_address: c.reg_address, phone: c.phone, email: c.email,
  };
}

function body(v: ApplicationFormValues): ApplicationInput {
  const consents: ConsentInput[] = [];
  if (v.consent_pd && v.pd_signed_at && v.pd_valid_until)
    consents.push({ kind: "pd", signed_at: v.pd_signed_at.format("YYYY-MM-DD"), valid_until: v.pd_valid_until.format("YYYY-MM-DD") });
  if (v.consent_bki && v.bki_signed_at && v.bki_valid_until)
    consents.push({ kind: "bki", signed_at: v.bki_signed_at.format("YYYY-MM-DD"), valid_until: v.bki_valid_until.format("YYYY-MM-DD") });
  return {
    client: { ...v.client, birth_date: v.client.birth_date.format("YYYY-MM-DD"), passport_issued: iso(v.client.passport_issued) || null,
              middle_name: v.client.middle_name || "", phone: v.client.phone || "", email: v.client.email || "",
              reg_address: v.client.reg_address || "", citizenship: v.client.citizenship || "" },
    employment: { employment_type: v.employment.employment_type, employer: v.employment.employer || "",
                  position: v.employment.position || "", experience_months: v.employment.experience_months ?? 0,
                  income_confirmed: v.employment.income_confirmed },
    application: { product_id: v.application.product_id, amount: v.application.amount, term_months: v.application.term_months,
                   purpose: v.application.purpose || "", channel: v.application.channel, marital_status: v.application.marital_status,
                   dependents: v.application.dependents ?? 0, education: v.application.education, housing: v.application.housing },
    consents,
  };
}

type CreateAttempt = { key: string; input: ApplicationInput; andRegister: boolean };

function operationKey() {
  // Web Crypto works on HTTPS and loopback; getRandomValues is also available
  // on non-secure development origins. No user information in the key.
  return Array.from(crypto.getRandomValues(new Uint8Array(24)), n => n.toString(16).padStart(2, "0")).join("");
}

/** Регистрация заявки (ПР 7-8, вариант «Зарегистрировать заявку»; С-1, С-2). */
export default function ApplicationForm() {
  const { id } = useParams();
  // Reset in-flight lookup and form state when moving between draft identities.
  return <Editor key={id ?? "new"} id={id} />;
}

function Editor({ id }: { id?: string }) {
  const nav = useNavigate();
  const loc = useLocation();
  const { message } = App.useApp();
  const [form] = Form.useForm<ApplicationFormValues>();
  const dict = useDictionaries();
  const products = useProducts();
  const [loading, setLoading] = useState(!!id);
  const [loadError, setLoadError] = useState("");
  const [busy, setBusy] = useState(false);
  const stateErrors: unknown = loc.state?.registrationErrors;
  const [errors, setErrors] = useState<string[]>(() => Array.isArray(stateErrors)
    ? stateErrors.filter((e: unknown): e is string => typeof e === "string") : []);
  const [known, setKnown] = useState("");
  const [consentDays, setConsentDays] = useState<number | null>(null);
  const [pendingCreate, setPendingCreate] = useState(false);
  const [revisionConflict, setRevisionConflict] = useState(false);
  const revision = useRef<number | null | undefined>(undefined);
  const lock = useRef(false);
  const attempt = useRef<CreateAttempt | null>(null);
  const lookup = useRef<AbortController | null>(null);
  const matchedPassport = useRef<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    api.get<{ values: { consent_days: number } }>("/api/settings", undefined, { signal: controller.signal })
      .then((r) => { if (!controller.signal.aborted && Number.isInteger(r.values.consent_days) && r.values.consent_days > 0) setConsentDays(r.values.consent_days); })
      .catch(() => { /* An explicit end date is required if settings are unavailable. */ });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!id) {
      form.setFieldsValue({
        client: { citizenship: "РФ" },
        employment: { employment_type: "employee", experience_months: 12 },
        application: { channel: "office", marital_status: "single", dependents: 0, education: "secondary",
                       housing: "own", term_months: 36 },
        consent_pd: false,
        consent_bki: false,
      });
      return;
    }
    const controller = new AbortController();
    api.get<EditableApplicationCard>(`/api/applications/${id}`, undefined, { signal: controller.signal })
      .then((c) => {
        if (controller.signal.aborted) return;
        // A registered application cannot be edited on this route, even after
        // a client lost the registration response.
        if (c.status !== "draft") { nav(`/applications/${c.id}`, { replace: true }); return; }
        revision.current = c.revision_id;
        const pd = c.consents.find((x) => x.kind === "pd");
        const bki = c.consents.find((x) => x.kind === "bki");
        form.setFieldsValue({
          client: clientFields(c.client),
          employment: c.employment,
          application: {
            product_id: c.application.product_id, amount: c.application.amount, term_months: c.application.term_months,
            purpose: c.application.purpose, channel: c.application.channel, marital_status: c.application.marital_status,
            dependents: c.application.dependents, education: c.application.education, housing: c.application.housing,
          },
          consent_pd: !!pd, consent_bki: !!bki,
          pd_signed_at: pd ? dayjs(pd.signed_at) : null,
          pd_valid_until: pd ? dayjs(pd.valid_until) : null,
          bki_signed_at: bki ? dayjs(bki.signed_at) : null,
          bki_valid_until: bki ? dayjs(bki.valid_until) : null,
        });
      })
      .catch((e: unknown) => { if (!controller.signal.aborted) setLoadError(errorMessage(e)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [id]);

  useEffect(() => () => lookup.current?.abort(), []);

  const passport = () => ({
    series: form.getFieldValue(["client", "passport_series"]) as string | undefined,
    number: form.getFieldValue(["client", "passport_number"]) as string | undefined,
  });

  const setConsentDefaults = (kind: ConsentKind) => {
    const signed = `${kind}_signed_at` as const;
    const until = `${kind}_valid_until` as const;
    const date = form.getFieldValue(signed) || dayjs();
    if (!form.getFieldValue(signed)) form.setFieldValue(signed, date);
    if (!form.getFieldValue(until) && consentDays !== null) form.setFieldValue(until, date.add(consentDays, "day"));
  };

  const onValuesChange = (changes: Partial<ApplicationFormValues>) => {
    if (changes.client) {
      // Any client edit invalidates a pending autofill. Abort alone is not
      // enough: compare the request identity and current passport on completion.
      lookup.current?.abort();
      lookup.current = null;
      if ("passport_series" in changes.client || "passport_number" in changes.client) {
        const { series, number } = passport();
        if (matchedPassport.current && matchedPassport.current !== `${series}:${number}`) {
          // Do not keep another identified client's autofilled personal details.
          form.setFieldsValue({ client: {
            last_name: "", first_name: "", middle_name: "",
            birth_date: undefined, passport_issued: null, citizenship: "РФ",
            reg_address: "", phone: "", email: "",
          } });
        }
        matchedPassport.current = null;
        setKnown("");
      }
    }
    if (changes.consent_pd === true) setConsentDefaults("pd");
    if (changes.consent_bki === true) setConsentDefaults("bki");
  };

  const findClient = async () => {
    if (lock.current || attempt.current) return;
    const { series, number } = passport();
    lookup.current?.abort();
    lookup.current = null;
    if (!series || !number || !/^\d{4}$/.test(series) || !/^\d{6}$/.test(number)) return;
    const controller = new AbortController();
    lookup.current = controller;
    setKnown("");
    try {
      const r = await api.get<ClientLookup | null>("/api/applications/clients/search",
        { passport_series: series, passport_number: number }, { signal: controller.signal });
      const current = passport();
      if (lookup.current !== controller || controller.signal.aborted || lock.current ||
          current.series !== series || current.number !== number || !r) return;
      // Defensive check against inconsistent server replies.
      if (r.client.passport_series !== series || r.client.passport_number !== number) return;
      form.setFieldsValue({ client: clientFields(r.client) });
      matchedPassport.current = `${series}:${number}`;
      setKnown(`Клиент уже обращался в Банк: заявок ${r.applications.length}, последняя — ${r.applications[0]?.number ?? "—"}`);
    } catch (e: unknown) {
      if (lookup.current === controller && !controller.signal.aborted) message.warning("Не удалось проверить паспорт. Проверьте данные вручную.");
    } finally {
      if (lookup.current === controller) lookup.current = null;
    }
  };

  const editDraft = (cardId: number, draftErrors: string[] = []) => {
    setErrors(draftErrors);
    if (String(cardId) !== id) nav(`/applications/${cardId}/edit`, { replace: true, state: { registrationErrors: draftErrors } });
  };

  const showRegistration = (card: EditableApplicationCard) => {
    if (card.status === "draft") {
      message.warning("Черновик сохранён, регистрация пока не подтверждена");
      editDraft(card.id);
      return;
    }
    if (card.status === "registered" || card.status === "collecting" || card.status === "scoring") {
      message.info("Заявка зарегистрирована; сбор данных и оценка ещё не завершены");
    } else if (card.status === "review" && card.scoring) {
      message.success("Заявка зарегистрирована, данные собраны и оценены");
    } else {
      message.info(`Заявка сохранена. Текущий статус: ${card.status_name}`);
    }
    nav(`/applications/${card.id}`, { replace: true });
  };

  const save = async (andRegister: boolean) => {
    // Ref is set before any await, guarding double-click / Enter before React renders.
    if (lock.current || revisionConflict) return;
    lock.current = true;
    lookup.current?.abort();
    setBusy(true);
    setErrors([]);
    try {
      let card: EditableApplicationCard;
      if (id) {
        let v: ApplicationFormValues;
        try { v = await form.validateFields(); } catch { return; }
        card = await api.put<EditableApplicationCard>("/api/applications/" + id, {
          ...body(v), ...(revision.current !== undefined ? { expected_revision_id: revision.current } : {}),
        });
        revision.current = card.revision_id;
      } else {
        const retrying = attempt.current !== null;
        if (!attempt.current) {
          let v: ApplicationFormValues;
          try { v = await form.validateFields(); } catch { return; }
          attempt.current = { input: body(v), key: operationKey(), andRegister };
        }
        const current = attempt.current;
        andRegister = current.andRegister;
        try {
          card = await api.post<EditableApplicationCard>("/api/applications", current.input, undefined,
            { headers: { "Idempotency-Key": current.key } });
        } catch (e: unknown) {
          // A lost response/5xx may mean the server already committed. Keep
          // exactly the same payload and key in memory; no PII in storage.
          if (retrying || !(e instanceof ApiError) || e.status >= 500 || e.status === 408) {
            setPendingCreate(true);
            message.warning("Ответ о сохранении не получен. Повторите ту же операцию, не создавая новую заявку.");
            return;
          }
          attempt.current = null;
          throw e;
        }
        attempt.current = null;
        setPendingCreate(false);
      }
      if (andRegister && card.status === "draft") {
        try {
          showRegistration(await api.post<EditableApplicationCard>("/api/applications/" + card.id + "/register", undefined, { expected_revision_id: card.revision_id }));
        } catch (e: unknown) {
          if (e instanceof ApiError && e.status === 409) {
            message.warning("Редакция или статус заявки изменились. Сверьте актуальную карточку перед повтором.");
            nav("/applications/" + card.id, { replace: true });
            return;
          }
          const details = validationErrors(e);
          if (details.length) {
            message.warning("Черновик сохранён, но зарегистрировать заявку нельзя");
            editDraft(card.id, details);
            return;
          }
          // No blind replay of register. GET the known draft/card and distinguish
          // a committed registration from failure or an unknown outcome.
          try {
            showRegistration(await api.get<EditableApplicationCard>(`/api/applications/${card.id}`));
          } catch {
            message.warning("Черновик сохранён. Статус регистрации не подтверждён; обновите карточку перед повтором.");
            nav(`/applications/${card.id}`, { replace: true });
          }
        }
        return;
      }
      if (card.status !== "draft") { showRegistration(card); return; }
      message.success("Черновик сохранён");
      nav(`/applications/${card.id}`, { replace: true });
    } catch (e: unknown) {
      if (id && e instanceof ApiError && e.status === 409) {
        setRevisionConflict(true);
        message.warning("Черновик изменён или уже зарегистрирован. Сверьте актуальную карточку перед повтором.");
      } else message.error(errorMessage(e));
    } finally {
      lock.current = false;
      setBusy(false);
    }
  };

  const employmentType = Form.useWatch(["employment", "employment_type"], form);
  const productId = Form.useWatch(["application", "product_id"], form);
  const consentPd = Form.useWatch("consent_pd", form);
  const consentBki = Form.useWatch("consent_bki", form);
  const product = products.find((p) => p.id === productId);
  const choice = (k: string) => Object.entries(dict?.choices[k] || {}).map(([value, label]) => ({ value, label }));

  if (loading) return <Skeleton active />;
  if (loadError) return <Alert type="error" showIcon message="Не удалось загрузить черновик" description={loadError} />;
  return (
    <>
      <Typography.Title level={3} className="page-title">
        {id ? "Черновик заявки" : "Новая заявка"}
      </Typography.Title>
      {errors.length > 0 && (
        <Alert type="error" showIcon style={{ marginBottom: 16 }} message="Заявку нельзя зарегистрировать"
               description={<ul style={{ margin: 0, paddingLeft: 18 }}>{errors.map((e) => <li key={e}>{e}</li>)}</ul>} />
      )}
      {revisionConflict && <Alert type="warning" showIcon style={{ marginBottom: 16 }}
        message="Нельзя сохранить устаревшую редакцию"
        description="Ваши несохранённые данные оставлены на экране. Откройте актуальную карточку, затем внесите изменения повторно после сверки."
        action={<Popconfirm title="Открыть актуальную карточку и отказаться от несохранённых изменений?" onConfirm={() => nav("/applications/" + id, { replace: true })}>
          <Button>Открыть карточку</Button>
        </Popconfirm>} />}
      {pendingCreate && <Alert type="warning" showIcon role="status" style={{ marginBottom: 16 }}
        message="Ответ о создании черновика не получен" description="Повтор отправит тот же запрос с тем же ключом. Не меняйте данные или не открывайте новую форму до получения результата." />}
      <Form form={form} layout="vertical" disabled={busy || pendingCreate || revisionConflict} onValuesChange={onValuesChange} aria-busy={busy}>
        <Row gutter={16}>
          <Col xs={24} xl={12}>
            <Card title="Клиент" style={{ marginBottom: 16 }}>
              <Row gutter={12}>
                <Col span={8}>
                  <Form.Item name={["client", "passport_series"]} label="Серия паспорта"
                             rules={[{ required: true, pattern: /^\d{4}$/, message: "4 цифры" }]}>
                    <Input maxLength={4} onBlur={findClient} />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={["client", "passport_number"]} label="Номер"
                             rules={[{ required: true, pattern: /^\d{6}$/, message: "6 цифр" }]}>
                    <Input maxLength={6} onBlur={findClient} />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={["client", "passport_issued"]} label="Дата выдачи" required tooltip="Обязательно для регистрации заявки">
                    <DatePicker format="DD.MM.YYYY" style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>
              {known && <Alert type="info" showIcon message={known} style={{ marginBottom: 12 }} />}
              <Row gutter={12}>
                <Col span={8}>
                  <Form.Item name={["client", "last_name"]} label="Фамилия" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={["client", "first_name"]} label="Имя" rules={[{ required: true }]}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={["client", "middle_name"]} label="Отчество">
                    <Input />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={12}>
                <Col span={8}>
                  <Form.Item name={["client", "birth_date"]} label="Дата рождения" rules={[{ required: true }]}>
                    <DatePicker format="DD.MM.YYYY" style={{ width: "100%" }} disabledDate={(d) => d.isAfter(dayjs())} />
                  </Form.Item>
                </Col>
                <Col span={16}>
                  <Form.Item name={["client", "citizenship"]} label="Гражданство" required tooltip="Обязательно для регистрации заявки">
                    <Input />
                  </Form.Item>
                </Col>
              </Row>
              <Form.Item name={["client", "reg_address"]} label="Адрес регистрации" required tooltip="Обязательно для регистрации заявки">
                <Input />
              </Form.Item>
              <Typography.Text type="secondary">Для регистрации укажите телефон или e-mail.</Typography.Text>
              <Row gutter={12}>
                <Col span={12}>
                  <Form.Item name={["client", "phone"]} label="Телефон">
                    <Input placeholder="+7 900 000-00-00" />
                  </Form.Item>
                </Col>
                <Col span={12}>
                  <Form.Item name={["client", "email"]} label="E-mail" rules={[{ type: "email" }]}>
                    <Input />
                  </Form.Item>
                </Col>
              </Row>
            </Card>
            <Card title="Занятость и доход" style={{ marginBottom: 16 }}>
              <Row gutter={12}>
                <Col span={12}>
                  <Form.Item name={["employment", "employment_type"]} label="Тип занятости">
                    <Select options={choice("employment_type")} />
                  </Form.Item>
                </Col>
                <Col span={12}>
                  <Form.Item name={["employment", "income_confirmed"]} label="Подтверждённый доход, руб./мес."
                             rules={[{ required: true }]}>
                    <InputNumber min={0} step={1000} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={12}>
                <Col span={10}>
                  <Form.Item name={["employment", "employer"]} label="Работодатель" required={employmentType === "employee"}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={["employment", "position"]} label="Должность" required={employmentType === "employee"}>
                    <Input />
                  </Form.Item>
                </Col>
                <Col span={6}>
                  <Form.Item name={["employment", "experience_months"]} label="Стаж, мес.">
                    <InputNumber min={0} max={900} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>
            </Card>
          </Col>
          <Col xs={24} xl={12}>
            <Card title="Параметры кредита" style={{ marginBottom: 16 }}>
              <Form.Item name={["application", "product_id"]} label="Кредитный продукт" rules={[{ required: true }]}>
                <Select options={products.filter((p) => p.active).map((p) => ({ value: p.id, label: p.name }))} />
              </Form.Item>
              {product && (
                <Typography.Paragraph type="secondary">
                  Сумма от {money(product.min_amount)} до {money(product.max_amount)} руб., срок {product.min_term}–
                  {product.max_term} мес., базовая ставка {product.base_rate} %
                </Typography.Paragraph>
              )}
              <Row gutter={12}>
                <Col span={12}>
                  <Form.Item name={["application", "amount"]} label="Сумма, руб." rules={[{ required: true }]}>
                    <InputNumber min={1} step={10000} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col span={12}>
                  <Form.Item name={["application", "term_months"]} label="Срок, мес." rules={[{ required: true }]}>
                    <InputNumber min={1} max={600} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={12}>
                <Col span={16}>
                  <Form.Item name={["application", "purpose"]} label="Цель кредита">
                    <Input />
                  </Form.Item>
                </Col>
                <Col span={8}>
                  <Form.Item name={["application", "channel"]} label="Канал">
                    <Select options={choice("channel")} />
                  </Form.Item>
                </Col>
              </Row>
            </Card>
            <Card title="Анкета" style={{ marginBottom: 16 }}>
              <Row gutter={12}>
                <Col span={12}>
                  <Form.Item name={["application", "marital_status"]} label="Семейное положение">
                    <Select options={choice("marital_status")} />
                  </Form.Item>
                </Col>
                <Col span={12}>
                  <Form.Item name={["application", "dependents"]} label="Иждивенцы">
                    <InputNumber min={0} max={20} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={12}>
                <Col span={12}>
                  <Form.Item name={["application", "education"]} label="Образование">
                    <Select options={choice("education")} />
                  </Form.Item>
                </Col>
                <Col span={12}>
                  <Form.Item name={["application", "housing"]} label="Жильё">
                    <Select options={choice("housing")} />
                  </Form.Item>
                </Col>
              </Row>
            </Card>
            <Card title="Согласия клиента (С-2)" style={{ marginBottom: 16 }}>
              <Form.Item name="consent_pd" valuePropName="checked" style={{ marginBottom: 8 }}>
                <Checkbox>Согласие на обработку персональных данных (152-ФЗ)</Checkbox>
              </Form.Item>
              <Form.Item name="consent_bki" valuePropName="checked" style={{ marginBottom: 8 }}>
                <Checkbox>Согласие на запрос кредитного отчёта в БКИ (218-ФЗ)</Checkbox>
              </Form.Item>
              {consentPd && <Row gutter={12}>
                <Col span={12}><Form.Item name="pd_signed_at" label="ПДн: дата подписания"
                  rules={[{ required: true, message: "Укажите дату подписания" }]}>
                  <DatePicker format="DD.MM.YYYY" disabledDate={(d) => d.isAfter(dayjs(), "day")} />
                </Form.Item></Col>
                <Col span={12}><Form.Item name="pd_valid_until" label="ПДн: действительно до" dependencies={["pd_signed_at"]}
                  rules={[{ required: true, message: "Укажите срок согласия" }, ({ getFieldValue }) => ({
                    validator(_, date) { return !date || !getFieldValue("pd_signed_at") || !date.isBefore(getFieldValue("pd_signed_at"), "day")
                      ? Promise.resolve() : Promise.reject(new Error("Срок раньше даты подписания")); },
                  })]}>
                  <DatePicker format="DD.MM.YYYY" />
                </Form.Item></Col>
              </Row>}
              {consentBki && <Row gutter={12}>
                <Col span={12}><Form.Item name="bki_signed_at" label="БКИ: дата подписания"
                  rules={[{ required: true, message: "Укажите дату подписания" }]}>
                  <DatePicker format="DD.MM.YYYY" disabledDate={(d) => d.isAfter(dayjs(), "day")} />
                </Form.Item></Col>
                <Col span={12}><Form.Item name="bki_valid_until" label="БКИ: действительно до" dependencies={["bki_signed_at"]}
                  rules={[{ required: true, message: "Укажите срок согласия" }, ({ getFieldValue }) => ({
                    validator(_, date) { return !date || !getFieldValue("bki_signed_at") || !date.isBefore(getFieldValue("bki_signed_at"), "day")
                      ? Promise.resolve() : Promise.reject(new Error("Срок раньше даты подписания")); },
                  })]}>
                  <DatePicker format="DD.MM.YYYY" />
                </Form.Item></Col>
              </Row>}
              <Typography.Text type="secondary">{consentDays === null
                ? "Срок по умолчанию не загружен: укажите даты действия вручную."
                : `Срок по умолчанию: ${consentDays} дней; можно указать фактические даты каждого согласия.`}</Typography.Text>
            </Card>
          </Col>
        </Row>
      </Form>
      <Space wrap>
        {pendingCreate ? <Button type="primary" size="large" loading={busy} disabled={busy || revisionConflict} onClick={() => save(false)}>
          Повторить сохранение
        </Button> : <>
          <Button type="primary" size="large" loading={busy} disabled={busy || revisionConflict} onClick={() => save(true)}>
            Зарегистрировать заявку
          </Button>
          <Button size="large" loading={busy} disabled={busy || revisionConflict} onClick={() => save(false)}>
            Сохранить черновик
          </Button>
        </>}
        {!pendingCreate && <Button size="large" disabled={busy} onClick={() => nav(-1)}>Отмена</Button>}
      </Space>
    </>
  );
}

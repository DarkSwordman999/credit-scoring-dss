import { useEffect, useRef, useState } from "react";
import { Alert, App, Button, Card, Col, Descriptions, Divider, Empty, Form, Input, InputNumber, List, Modal, Popconfirm,
  Progress, Radio, Row, Select, Skeleton, Space, Table, Tabs, Tag, Timeline, Tooltip, Typography, Upload } from "antd";
import { ArrowDownOutlined, ArrowUpOutlined, DownloadOutlined, EditOutlined, ReloadOutlined, UploadOutlined,
  WarningOutlined } from "@ant-design/icons";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, ApiError, download } from "../api";
import { useAuth } from "../auth";
import { CLASS_COLORS, d, dt, money, num, OUTCOMES, pct, REC_COLORS, STATUS_COLORS } from "../format";
import { useAction, useDictionaries, useLoad } from "../hooks";
import type { ApplicationCardResponse, ApplicationHistoryEntry, DecisionInput, PolicySnapshot, ScoringEvidence, TermsComparison } from "../applicationTypes";

import { basisLabels, overrideLabels, proposedTerms, refusalLabels } from "../terms";

const CHECKS: Record<string, string> = {
  passport: "Паспорт (база недействительных)",
  rosfin: "Перечень Росфинмониторинга",
  stoplist: "Внутренний стоп-лист Банка",
};

// Show the historical rule, not the mutable current policy registry.
function policyEvidence(snapshot?: PolicySnapshot | null): { label: string; detail: string } {
  if (!snapshot || snapshot.schema !== 1) {
    return { label: "Снимок матрицы недоступен",
             detail: "Для этой оценки историческое правило не сохранено; по нынешней политике оно не восстанавливается." };
  }
  if (snapshot.basis === "stop_factors") {
    return { label: "Стоп-факторы: матрица не применялась",
             detail: "Оценка остановлена до присвоения класса риска. Сработали: " + (snapshot.stop_factor_codes || []).join(", ") };
  }
  if (snapshot.basis === "no_matching_rule") {
    return { label: "Нет подходящей ячейки матрицы",
             detail: "Действующее на момент оценки правило не найдено; сформирована рекомендация отказа." };
  }
  const r = snapshot.rule;
  if (snapshot.basis !== "matrix" || !r) return { label: "Снимок матрицы недоступен", detail: "Неизвестный формат снимка." };
  const band = `[${pct(r.pdn_from, 3)}; ${pct(r.pdn_to, 3)})`;
  const pdBand = `[${pct(snapshot.pd_from, 3)}; ${snapshot.pd_to == null ? "без верхней границы" : pct(snapshot.pd_to, 3)})`;
  return {
    label: `Ячейка ${r.risk_class} × ПДН ${band}`,
    detail: `Диапазон PD: ${pdBand}. Правило: ${OUTCOMES[r.decision] || r.decision}; множитель суммы ${num(r.amount_factor, 3)}; надбавка ${num(r.rate_add, 3)} п.п.`
      + (snapshot.terms_rejection_reason ? ` Причина: ${snapshot.terms_rejection_reason}.` : snapshot.recommendation !== r.decision ? " Итоговая рекомендация изменена после ограничений условий." : "")
      + " Сохранено при оценке. Экспертная политика исследовательского стенда, не норматив банка."
  };
}

export default function ApplicationCard() {
  const { id } = useParams();
  const nav = useNavigate();
  const { user } = useAuth();
  const dict = useDictionaries();
  const { busy, run } = useAction();
  const { message } = App.useApp();
  const { data: c, loading, setData } = useLoad(() => api.get<ApplicationCardResponse>(`/api/applications/${id}`), [id]);
  const [decision, setDecision] = useState<"underwriter" | "committee" | null>(null);
  const [staleBlocked, setStaleBlocked] = useState(false);
  const refreshAfterConflict = async () => {
    setDecision(null);
    setStaleBlocked(true);
    try {
      const current = await api.get<ApplicationCardResponse>("/api/applications/" + id);
      setData(current);
      setStaleBlocked(false);
    } catch { message.error("Не удалось обновить карточку. Повторите обновление перед принятием решения."); }
  };

  if (loading && !c) return <Skeleton active />;
  if (!c) return null;
  const a = staleBlocked ? [] : c.actions;
  const sc = c.scoring;
  const choice = (k: string, v: string) => dict?.choices[k]?.[v] || v;

  const act = async (path: string, ok: string, body?: unknown) => {
    const r = await run(() => api.post<ApplicationCardResponse>("/api/applications/" + id + "/" + path, body,
      path === "register" ? { expected_revision_id: c.revision_id } : undefined), path === "register" || path === "issue" ? undefined : ok);
    if (r) {
      setData(r);
      if (path === "register") message.info("Заявка: " + r.status_name);
      if (path === "issue") {
        if (r.loan && r.status === "issued") message.success("Кредит выдан");
        else message.warning("Выдача не подтверждена. Проверьте состояние операции.");
      }
    } else if (path === "register" || path === "issue") refreshAfterConflict();
  };

  return (
    <>
      <div className="toolbar">
        <Typography.Title level={3} className="page-title" style={{ marginBottom: 0 }}>
          Заявка {c.number}
        </Typography.Title>
        <Tag color={STATUS_COLORS[c.status]} style={{ fontSize: 14, padding: "2px 10px" }}>
          {c.status_name}
        </Tag>
        <span className="spacer" />
        <Space wrap>
          {a.includes("edit") && (
            <Button icon={<EditOutlined />} onClick={() => nav(`/applications/${id}/edit`)}>
              Изменить
            </Button>
          )}
          {a.includes("register") && (
            <Button type="primary" loading={busy} onClick={() => act("register", "Заявка зарегистрирована")}>
              Зарегистрировать
            </Button>
          )}
          {a.includes("collect") && (
            <Button icon={<ReloadOutlined />} loading={busy} onClick={() => act("collect", "Запрос выполнен")}>
              Повторить запрос в БКИ и АБС
            </Button>
          )}
          {a.includes("return") && (
            <Button type="primary" loading={busy} onClick={() => act("return", "Заявка возвращена на рассмотрение")}>
              Документы получены
            </Button>
          )}
          {a.includes("rescore") && (
            <Button icon={<ReloadOutlined />} loading={busy} onClick={() => act("rescore", "Оценка пересчитана")}>
              Пересчитать оценку
            </Button>
          )}
          {a.includes("decide") && (
            <Button type="primary" onClick={() => setDecision("underwriter")}>
              Принять решение
            </Button>
          )}
          {a.includes("committee") && (
            <Button type="primary" onClick={() => setDecision("committee")}>
              Решение кредитного комитета
            </Button>
          )}
          {a.includes("issue") && (
            <Popconfirm title="Передать заявку в АБС для оформления договора?" onConfirm={() => act("issue", "Кредит выдан")}>
              <Button type="primary" loading={busy}>
                Кредит выдан
              </Button>
            </Popconfirm>
          )}
          {a.includes("refuse") && (
            <Popconfirm title={c.status === "draft" ? "Закрыть черновик без удаления истории?" : "Клиент отказался от кредита?"} onConfirm={() => act("refuse", "Отказ клиента зафиксирован", { comment: "" })}>
              <Button danger loading={busy}>
                {c.status === "draft" ? "Закрыть черновик" : "Отказ клиента"}
              </Button>
            </Popconfirm>
          )}
        </Space>
      </div>

      {staleBlocked && <Alert type="warning" showIcon style={{ marginBottom: 16 }}
        message="Требуется заново проверить актуальную оценку" description="До успешной загрузки карточки действия заблокированы."
        action={<Button onClick={refreshAfterConflict}>Обновить карточку</Button>} />}
      {c.revision_status === "legacy_unknown" && <Alert type="info" showIcon style={{ marginBottom: 16 }}
        message="Историческая редакция заявки не подтверждена" description="Нынешние данные клиента не доказывают, что на момент старого решения они были такими же." />}
      {c.issuance?.status === "pending_reconciliation" && <Alert type="warning" showIcon style={{ marginBottom: 16 }}
        message="Выдача ожидает подтверждения" description={"Не создавайте новый договор, пока операция не сверена. Идентификатор операции: " + c.issuance.operation_id} />}
      {c.revision_status === "review_refresh" && <Alert type="info" showIcon style={{ marginBottom: 16 }}
        message="Редакция сохранена при повторном рассмотрении" description="Это новый зафиксированный снимок, а не восстановление исходной исторической регистрации." />}
      {c.legacy_active_conflict && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }}
               message="Исторический конфликт активных заявок"
               description="Старые заявки сохранены. Новая заявка недоступна до завершения всех активных. Сверьте историю и работайте по обычному порядку и полномочиям; не закрывайте заявку без основания." />
      )}
      {c.collection && c.status === "collecting" && (
        <Alert type={c.collection.status === "failed" ? "error" : "warning"} showIcon style={{ marginBottom: 16 }}
               message="Сбор данных не завершён" description={c.collection.message} />
      )}
      {c.status === "docs_required" && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }} message="Андеррайтер запросил документы"
               description={[...c.decisions].reverse().find((x) => x.outcome === "docs")?.comment} />
      )}

      {!!c.privacy_requests_pending?.length && (
        <Alert type="warning" showIcon style={{ marginBottom: 16 }}
          message="Запрос на отзыв согласия ожидает рассмотрения"
          description="Обратитесь к ответственному за ПДн. Регистрация запроса не является выполненным отзывом или удалением данных." />
      )}

      <div className="card-grid">
        <div>
          <Card title="Клиент и кредит" size="small" style={{ marginBottom: 16 }}>
            {c.identity_is_current && <Typography.Paragraph type="secondary">ФИО, паспорт, адрес и контакты из текущего справочника клиента. Не являются историческим снимком.</Typography.Paragraph>}
            <Descriptions column={2} size="small">
              <Descriptions.Item label="Клиент" span={2}><Link to={`/clients/${c.client.id}`}><b>{c.client.full_name}</b></Link></Descriptions.Item>
              <Descriptions.Item label="Дата рождения">{d(c.client.birth_date)}</Descriptions.Item>
              <Descriptions.Item label="Паспорт">{c.client.passport_series} {c.client.passport_number}</Descriptions.Item>
              <Descriptions.Item label="Гражданство">{c.client.citizenship}</Descriptions.Item>
              <Descriptions.Item label="Телефон">{c.client.phone || "—"}</Descriptions.Item>
              <Descriptions.Item label="Адрес" span={2}>{c.client.reg_address || "—"}</Descriptions.Item>
              <Descriptions.Item label="Занятость">{choice("employment_type", c.employment.employment_type)}</Descriptions.Item>
              <Descriptions.Item label="Стаж">{c.employment.experience_months} мес.</Descriptions.Item>
              <Descriptions.Item label="Работодатель" span={2}>
                {[c.employment.employer, c.employment.position].filter(Boolean).join(", ") || "—"}
              </Descriptions.Item>
              <Descriptions.Item label="Доход">{money(c.employment.income_confirmed)} руб./мес.</Descriptions.Item>
              <Descriptions.Item label="Иждивенцы">{c.application.dependents}</Descriptions.Item>
              <Descriptions.Item label="Семья">{choice("marital_status", c.application.marital_status)}</Descriptions.Item>
              <Descriptions.Item label="Образование">{choice("education", c.application.education)}</Descriptions.Item>
              <Descriptions.Item label="Жильё">{choice("housing", c.application.housing)}</Descriptions.Item>
              <Descriptions.Item label="Канал">{choice("channel", c.application.channel)}</Descriptions.Item>
            </Descriptions>
            <Divider style={{ margin: "8px 0" }} />
            <Descriptions column={2} size="small">
              <Descriptions.Item label="Продукт" span={2}>{c.application.product}</Descriptions.Item>
              <Descriptions.Item label="Сумма"><b>{money(c.application.amount)} руб.</b></Descriptions.Item>
              <Descriptions.Item label="Срок">{c.application.term_months} мес.</Descriptions.Item>
              <Descriptions.Item label="Цель">{c.application.purpose || "—"}</Descriptions.Item>
              <Descriptions.Item label="Базовая ставка">{c.application.base_rate} %</Descriptions.Item>
              <Descriptions.Item label="Специалист" span={2}>{c.officer}</Descriptions.Item>
              <Descriptions.Item label="Зарегистрирована" span={2}>{dt(c.registered_at)}</Descriptions.Item>
            </Descriptions>
            <Divider style={{ margin: "8px 0" }} />
            <Space wrap>
              {["pd", "bki"].map((k) => {
                const x = c.consents.find((y) => y.kind === k);
                return (
                  <Tag key={k} color={x ? "green" : "red"}>
                    {k === "pd" ? "Согласие на обработку ПДн" : "Согласие на запрос в БКИ"}
                    {x ? ` до ${d(x.valid_until)}` : ": нет"}
                  </Tag>
                );
              })}
            </Space>
            {user?.role === "head" && (
              <Space wrap style={{ marginTop: 8 }}>
                {["pd", "bki"].filter(k => !c.privacy_requests_pending?.some((r) => r.kind === k)).map(k =>
                  <Popconfirm key={k}
                    title="Полномочия заявителя проверены через доверенный канал?"
                    description="Будет зарегистрирован запрос, но согласие и данные не изменятся."
                    okText="Зарегистрировать"
                    onConfirm={async () => {
                      const result = await run(() => api.post(`/api/applications/${id}/privacy-withdrawal-request`, {
                        kind: k, identity_verified: true
                      }), "Запрос зарегистрирован, ожидает рассмотрения");
                      if (result) setData(await api.get<ApplicationCardResponse>(`/api/applications/${id}`));
                    }}>
                    <Button size="small">Запрос отзыва {k === "pd" ? "ПДн" : "БКИ"}</Button>
                  </Popconfirm>
                )}
              </Space>
            )}
          </Card>

          <Dossier c={c} />
          <Documents c={c} onChange={setData} />
        </div>

        <div>
          <Scoring sc={sc} c={c} />
          <TermsPanel terms={c.terms_comparison} />
          <Card title="Решения" size="small" style={{ marginBottom: 16 }}>
            {c.decisions.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Решений ещё нет" />
            ) : (
              <Timeline
                items={c.decisions.map((x) => ({
                  color: x.outcome === "reject" ? "red" : x.outcome === "committee" || x.outcome === "docs" ? "orange" : "green",
                  children: (
                    <>
                      <b>{OUTCOMES[x.outcome] || x.outcome}</b> · {x.stage === "committee" ? "кредитный комитет" : "андеррайтер"} ·{" "}
                      {x.user} · {dt(x.created_at)}
                      {x.amount !== null && (
                        <div>
                          {money(x.amount)} руб. на {x.term_months} мес. под {num(x.rate)} %
                        </div>
                      )}
                      {x.recommendation && x.outcome !== x.recommendation && x.outcome !== "committee" && x.outcome !== "docs" && (
                        <Tag color="orange" style={{ marginTop: 4 }}>
                          отличается от рекомендации «{dict?.recommendations[x.recommendation]}»
                        </Tag>
                      )}
                      {x.outcome === "reject" && <div>Причина для клиента: {x.refusal_reason_code ? refusalLabels[x.refusal_reason_code] : "историческая причина не раскрывается"}</div>}
                      <div><Typography.Text type="secondary">Оценка: {x.scoring_result_id ?? "связь не подтверждена"}; редакция: {x.application_revision_id ?? "не подтверждена"}</Typography.Text></div>
                      {x.comment && <div><Typography.Text type="secondary">{x.comment}</Typography.Text></div>}
                    </>
                  ),
                }))}
              />
            )}
            {c.status === "rejected" && (
              <Alert type="info" showIcon message="Причина отказа для клиента"
                description={refusalLabels[[...c.decisions].reverse().find(x => x.outcome === "reject")?.refusal_reason_code ?? "not_disclosed"]} />
            )}
            {c.loan && (
              <Alert type="success" showIcon style={{ marginTop: 8 }} message={`Кредитный договор ${c.loan.contract_number}`}
                     description={`Выдан ${d(c.loan.issued_at)}: ${money(c.loan.amount)} руб. на ${c.loan.term_months} мес. под ${num(c.loan.rate)} %`} />
            )}
          </Card>
          <Card size="small" style={{ marginBottom: 16 }}>
            <Tabs
              size="small"
              items={[
                {
                  key: "n",
                  label: `Уведомления (${c.notifications.length})`,
                  children: (
                    <List size="small" dataSource={c.notifications} locale={{ emptyText: "Нет" }}
                          renderItem={(n) => (
                            <List.Item>
                              <List.Item.Meta title={`${n.channel === "sms" ? "SMS" : "E-mail"} ${n.recipient} · ${dt(n.created_at)}`}
                                              description={<><Tag>{({simulated: "Имитация", queued: "В очереди", delivered: "Доставлено", legacy_unknown: "Исторический статус неизвестен"} as const)[n.status ?? "legacy_unknown"]}</Tag>{n.status !== "legacy_unknown" && n.status !== undefined ? n.text : ""}</>} />
                            </List.Item>
                          )} />
                  ),
                },
                { key: "h", label: "Журнал действий", children: <History id={c.id} /> },
              ]}
            />
          </Card>
        </div>
      </div>

      {decision && user && (
        <DecisionModal c={c} stage={decision} limit={c.user_limit} onClose={() => setDecision(null)}
                       onStale={refreshAfterConflict}
                       onDone={(r) => {
                         setData(r);
                         setDecision(null);
                       }} />
      )}
    </>
  );
}

function Scoring({ sc, c }: { sc: ScoringEvidence | null; c: ApplicationCardResponse }) {
  if (!sc) {
    return (
      <Card title="Оценка кредитоспособности" size="small" style={{ marginBottom: 16 }}>
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE}
               description={c.status === "draft" ? "Оценка появится после регистрации заявки" : "Оценка ещё не рассчитана"} />
      </Card>
    );
  }
  const up = sc.factors.filter((f) => f.effect === "risk_up");
  const down = sc.factors.filter((f) => f.effect === "risk_down");
  const pdn = c.terms_comparison
    ? c.terms_comparison.scoring_id === sc.id ? c.terms_comparison.requested?.pdn ?? null : null
    : sc.pdn;
  const pdnPct = pdn === null ? null : Math.round(pdn * 100);
  return (
    <Card size="small" style={{ marginBottom: 16 }}
          title={<>Оценка кредитоспособности {sc.fallback && <Tag color="orange">резервная методика</Tag>}</>}
          extra={<Typography.Text type="secondary">{sc.model_version ? `методика v${sc.model_version}` : sc.model_name} · {dt(sc.created_at)}</Typography.Text>}>
      <Typography.Paragraph type="secondary">Оценка №{sc.id} · редакция {sc.application_revision_id ?? "не подтверждена"}
        {sc.evaluation_snapshot_status === "legacy_unknown" && " · исторический снимок не подтверждён"}</Typography.Paragraph>
      {sc.stop_factors.length > 0 && (
        <Alert type="error" showIcon icon={<WarningOutlined />} style={{ marginBottom: 12 }}
               message="Сработали стоп-факторы кредитной политики"
               description={<ul style={{ margin: 0, paddingLeft: 18 }}>{sc.stop_factors.map((s) => (
                 <li key={s.code}><b>{s.code}</b> — {s.description}</li>))}</ul>} />
      )}
      <Row gutter={16} align="middle">
        <Col span={8}>
          <Typography.Text type="secondary">Вероятность дефолта</Typography.Text>
          <div className="pd-big">{sc.pd === null ? "—" : pct(sc.pd, 2)}</div>
          {sc.score !== null && <Typography.Text type="secondary">балл {num(sc.score, 0)}</Typography.Text>}
        </Col>
        <Col span={6}>
          <Typography.Text type="secondary">Класс риска</Typography.Text>
          <div>
            {sc.risk_class ? <Tag color={CLASS_COLORS[sc.risk_class]} style={{ fontSize: 22, padding: "4px 14px" }}>{sc.risk_class}</Tag> : "—"}
          </div>
        </Col>
        <Col span={10}>
          <Typography.Text type="secondary">Долговая нагрузка (ПДН)</Typography.Text>
          {pdnPct === null || pdn === null ? <div>—</div> :
            <Progress percent={Math.min(pdnPct, 100)} format={() => `${pdnPct} %`}
                      status={pdn >= 0.8 ? "exception" : pdn >= 0.5 ? "normal" : "success"}
                      strokeColor={pdn >= 0.8 ? undefined : pdn >= 0.5 ? "#faad14" : undefined} />}
        </Col>
      </Row>
      {sc.pd !== null && <Alert type="warning" showIcon style={{ marginTop: 12 }}
               message="PD — расчётная оценка, банковская калибровка не подтверждена"
               description="Индивидуальный доверительный интервал не рассчитан. Учитывайте подтверждённые данные и решение специалиста." />}
      <Divider style={{ margin: "12px 0" }} />
      <Space direction="vertical" style={{ width: "100%" }}>
        <div>
          Рекомендация: <Tag color={REC_COLORS[sc?.recommendation ?? ""]} style={{ fontSize: 14 }}>{sc?.recommendation_name}</Tag>
        </div>
        <Typography.Text type="secondary">
          <Tooltip title={policyEvidence(sc.policy_snapshot).detail}>
            <span>{policyEvidence(sc.policy_snapshot).label}</span>
          </Tooltip>
          {" — "}{policyEvidence(sc.policy_snapshot).detail}
        </Typography.Text>
        {sc?.rec_amount != null && (
          <div>
            Рекомендуемые условия: <b>{money(sc?.rec_amount)} руб.</b> на <b>{sc?.rec_term} мес.</b> под <b>{num(sc?.rec_rate)} %</b>
            {sc?.rec_amount < c.application.amount && (
              <Typography.Text type="secondary"> (запрошено {money(c.application.amount)} руб.)</Typography.Text>
            )}
          </div>
        )}
      </Space>
      {sc.factors.length > 0 && (
        <>
          <Divider style={{ margin: "12px 0" }} orientation="left" plain>
            Факторы, повлиявшие на оценку
          </Divider>
          <Row gutter={16}>
            <Col xs={24} md={12}>
              <Typography.Text strong className="factor-up"><ArrowUpOutlined /> Повышают риск</Typography.Text>
              <List size="small" dataSource={up} locale={{ emptyText: "Нет" }} renderItem={(f) => (
                <List.Item>
                  <Tooltip title={`Значение: ${f.value}; баллов ${f.points}`}>
                    <span><b>{f.label}</b>: {f.bin}</span>
                  </Tooltip>
                  <span className="factor-up">{f.contribution}</span>
                </List.Item>
              )} />
            </Col>
            <Col xs={24} md={12}>
              <Typography.Text strong className="factor-down"><ArrowDownOutlined /> Снижают риск</Typography.Text>
              <List size="small" dataSource={down} locale={{ emptyText: "Нет" }} renderItem={(f) => (
                <List.Item>
                  <Tooltip title={`Значение: ${f.value}; баллов ${f.points}`}>
                    <span><b>{f.label}</b>: {f.bin}</span>
                  </Tooltip>
                  <span className="factor-down">+{f.contribution}</span>
                </List.Item>
              )} />
            </Col>
          </Row>
        </>
      )}
      {c.scoring_history.length > 1 && (
        <Typography.Paragraph type="secondary" style={{ marginTop: 8, marginBottom: 0 }}>
          Оценок по заявке: {c.scoring_history.length}. Предыдущие:{" "}
          {c.scoring_history.slice(1).map((h) => (
            <Tooltip key={h.id} title={policyEvidence(h.policy_snapshot).detail}>
              <span style={{ display: "block" }}>{dt(h.created_at)} — {policyEvidence(h.policy_snapshot).label}</span>
            </Tooltip>
          ))}
        </Typography.Paragraph>
      )}
    </Card>
  );
}

function Dossier({ c }: { c: ApplicationCardResponse }) {
  const r = c.credit_report;
  const b = c.abs;
  return (
    <Card title="Кредитное досье" size="small" style={{ marginBottom: 16 }}>
      <Tabs
        size="small"
        items={[
          {
            key: "bki",
            label: "Отчёт БКИ",
            children: !r ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Отчёт не получен" /> : !r.found ? (
              <Alert type="info" showIcon message="Субъект в бюро не найден — кредитной истории нет" />
            ) : (
              <Descriptions column={2} size="small">
                <Descriptions.Item label="Кредитов в истории">{r.loans_count}</Descriptions.Item>
                <Descriptions.Item label="Действующих">{r.active_loans}</Descriptions.Item>
                <Descriptions.Item label="Задолженность">{money(r.total_debt)} руб.</Descriptions.Item>
                <Descriptions.Item label="Платежи в месяц">{money(r.monthly_payments)} руб.</Descriptions.Item>
                <Descriptions.Item label="Макс. просрочка">{r.max_dpd} дн.</Descriptions.Item>
                <Descriptions.Item label="Текущая просрочка">{r.current_dpd} дн.</Descriptions.Item>
                <Descriptions.Item label="Просрочек 30+ за год">{r.dpd30_12m}</Descriptions.Item>
                <Descriptions.Item label="Запросов за 6 мес.">{r.inquiries_6m}</Descriptions.Item>
                <Descriptions.Item label="Кредитная история">{r.history_months} мес.</Descriptions.Item>
                <Descriptions.Item label="Банкротство">{r.bankruptcy ? <Tag color="red">да</Tag> : "нет"}</Descriptions.Item>
                <Descriptions.Item label="Получен" span={2}>{dt(r.received_at)}</Descriptions.Item>
              </Descriptions>
            ),
          },
          {
            key: "abs",
            label: "Данные АБС",
            children: !b ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Данные не получены" /> : !b.is_client ? (
              <Alert type="info" showIcon message="Не является клиентом Банка" />
            ) : (
              <Descriptions column={2} size="small">
                <Descriptions.Item label="Клиент Банка">{b.client_since_months} мес.</Descriptions.Item>
                <Descriptions.Item label="Зарплатный проект">{b.salary_project ? "да" : "нет"}</Descriptions.Item>
                <Descriptions.Item label="Зарплата">{money(b.salary_avg)} руб./мес.</Descriptions.Item>
                <Descriptions.Item label="Счетов">{b.accounts_count}</Descriptions.Item>
                <Descriptions.Item label="Вклады">{money(b.deposits_balance)} руб.</Descriptions.Item>
                <Descriptions.Item label="Кредитов в Банке">{b.bank_loans_count}</Descriptions.Item>
              </Descriptions>
            ),
          },
          {
            key: "chk",
            label: "Проверки",
            children: c.verifications.length === 0 ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Проверки не выполнялись" /> : (
              <List size="small" dataSource={c.verifications} renderItem={(v) => (
                <List.Item>
                  <span>{CHECKS[v.check] || v.check}</span>
                  <Tag color={v.passed ? "green" : "red"}>{v.message}</Tag>
                </List.Item>
              )} />
            ),
          },
          {
            key: "f",
            label: "Признаки",
            children: !c.scoring ? <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} /> : (
              <Table size="small" rowKey="name" pagination={false} scroll={{ y: 320 }} dataSource={c.scoring.features}
                     columns={[{ title: "Признак", dataIndex: "label" }, { title: "Значение", dataIndex: "value", align: "right" }]} />
            ),
          },
        ]}
      />
    </Card>
  );
}

function Documents({ c, onChange }: { c: ApplicationCardResponse; onChange: (x: ApplicationCardResponse) => void }) {
  const { message } = App.useApp();
  const { run } = useAction();
  const [kind, setKind] = useState("паспорт");
  const can = c.actions.includes("upload");
  const canDelete = can && (c.status === "draft" || c.status === "docs_required");
  return (
    <Card title={`Документы (${c.documents.length})`} size="small" style={{ marginBottom: 16 }}
          extra={can && (
            <Space>
              <Select size="small" value={kind} onChange={setKind} style={{ width: 170 }}
                      options={["паспорт", "справка о доходах", "трудовая книжка", "иной документ"].map((x) => ({ value: x, label: x }))} />
              <Upload showUploadList={false} accept=".pdf,.jpg,.jpeg,.png"
                      customRequest={async ({ file }) => {
                        const fd = new FormData();
                        fd.append("kind", kind);
                        fd.append("file", file as Blob);
                        try {
                          onChange(await api.post<ApplicationCardResponse>(`/api/applications/${c.id}/documents`, fd));
                          message.success("Документ прикреплён");
                        } catch (e: unknown) {
                          message.error(e instanceof Error ? e.message : "Ошибка загрузки");
                        }
                      }}>
                <Button size="small" icon={<UploadOutlined />}>Прикрепить</Button>
              </Upload>
            </Space>
          )}>
      <List size="small" dataSource={c.documents} locale={{ emptyText: "Документы не прикреплены (PDF, JPG, PNG до 20 МБ)" }}
            renderItem={(x) => (
              <List.Item actions={[
                <Button key="d" size="small" type="link" icon={<DownloadOutlined />}
                        onClick={() => run(() => download(`/api/applications/${c.id}/documents/${x.id}`))} />,
                ...(canDelete ? [
                  <Popconfirm key="x" title="Удалить документ?" onConfirm={async () => {
                    const r = await run(() => api.del<ApplicationCardResponse>(`/api/applications/${c.id}/documents/${x.id}`), "Удалён");
                    if (r) onChange(r);
                  }}>
                    <Button size="small" type="link" danger>удалить</Button>
                  </Popconfirm>,
                ] : []),
              ]}>
                <List.Item.Meta title={x.filename} description={`${x.kind} · ${Math.ceil(x.size / 1024)} КБ · ${dt(x.uploaded_at)}`} />
              </List.Item>
            )} />
    </Card>
  );
}

function History({ id }: { id: number }) {
  const { data } = useLoad(() => api.get<ApplicationHistoryEntry[]>(`/api/applications/${id}/history`), [id]);
  return (
    <Timeline style={{ marginTop: 8 }} items={(data || []).map((h) => ({
      children: (
        <>
          <b>{h.action}</b> · {h.user} · {dt(h.created_at)}
          {Object.keys(h.changes || {}).length > 0 && (
            <div style={{ fontSize: 12, color: "#666" }}>
              {Object.entries(h.changes || {}).map(([k, v]) => `${k}: ${Array.isArray(v) ? `${v[0] ?? "—"} → ${v[1] ?? "—"}` : v}`).join("; ")}
            </div>
          )}
        </>
      ),
    }))} />
  );
}

function TermsPanel({ terms }: { terms?: TermsComparison | null }) {
  if (!terms) return null;
  const rows = [
    { label: "Запрошено", row: terms.requested },
    { label: "Рекомендовано", row: terms.recommended },
    { label: "Итоговое одобрение", row: terms.final },
  ];
  return <Card title="Сравнение условий" size="small" style={{ marginBottom: 16 }}>
    <Typography.Paragraph type="secondary">{basisLabels[terms.basis_status]} · доход {money(terms.income)} руб./мес. ({({abs_salary: "зарплатный проект", confirmed_income: "подтверждённый доход", stored_scoring_income: "сохранённый доход; источник неизвестен", unavailable: "неизвестен"})[terms.income_source]}); существующие платежи {money(terms.existing_monthly_payments)} руб./мес.</Typography.Paragraph>
    <Table size="small" pagination={false} rowKey="label" dataSource={rows}
      columns={[
        { title: "Условия", dataIndex: "label" },
        { title: "Сумма, руб.", render: (_, r) => money(r.row?.amount) },
        { title: "Срок / ставка", render: (_, r) => r.row ? String(r.row.term_months) + " мес. / " + num(r.row.rate) + "%" : "—" },
        { title: "Платёж, руб./мес.", render: (_, r) => num(r.row?.monthly_payment, 2) },
        { title: "ПДН", render: (_, r) => pct(r.row?.pdn) },
      ]} />
  </Card>;
}

function DecisionModal({ c, stage, limit, onClose, onDone, onStale }: {
  c: ApplicationCardResponse; stage: "underwriter" | "committee"; limit: number | null; onClose: () => void; onStale: () => void; onDone: (r: ApplicationCardResponse) => void;
}) {
  const sc = c.scoring;
  const [form] = Form.useForm<DecisionInput>();
  const { message } = App.useApp();
  const [busy, setBusy] = useState(false);
  const lock = useRef(false);
  const [minLen, setMinLen] = useState(20);
  useEffect(() => {
    api.get<{ values: { comment_min: number } }>("/api/settings").then((r) => setMinLen(r.values.comment_min)).catch(() => undefined);
  }, []);
  const outcome = Form.useWatch("outcome", form) as string | undefined;
  const amount = Form.useWatch("amount", form) as number | undefined;
  const rate = Form.useWatch("rate", form) as number | undefined;
  const term = Form.useWatch("term_months", form);
  const comment = (Form.useWatch("comment", form) as string | undefined) || "";
  const approve = outcome === "approve" || outcome === "approve_changed";
  const proposed = approve ? proposedTerms(c.terms_comparison, amount, term, rate) : null;
  const reference = c.terms_comparison?.recommended ?? c.terms_comparison?.requested;
  const differs = !!outcome && outcome !== "docs" && (
    outcome !== sc?.recommendation ||
    (approve && ((sc?.rec_amount != null && amount !== undefined && amount > sc.rec_amount + 0.005) ||
      (sc?.rec_rate != null && rate !== undefined && rate < sc.rec_rate - 0.005) ||
      (!!c.terms_comparison && ((reference?.term_months != null && term !== undefined && term !== reference.term_months) ||
        proposed?.pdn == null || (!!reference?.pdn_band && proposed.pdn_band !== reference.pdn_band))))));
  const overLimit = approve && limit !== null && amount !== undefined && amount > limit;
  const last = [...c.decisions].reverse().find((x) => x.outcome === "committee");

  const submit = async (v: DecisionInput) => {
    if (lock.current) return;
    lock.current = true;
    setBusy(true);
    try {
      const r = await api.post<ApplicationCardResponse>("/api/applications/" + c.id + "/" + (stage === "committee" ? "committee" : "decision"), {
        outcome: v.outcome, amount: approve ? v.amount ?? null : null, term_months: approve ? v.term_months ?? null : null,
        rate: approve ? v.rate ?? null : null, comment: v.comment || "",
        ...(c.revision_id !== undefined ? { reviewed_scoring_id: sc?.id ?? null } : {}),
        ...(v.outcome === "reject" ? { refusal_reason_code: v.refusal_reason_code } : {}),
      });
      message.success("Решение сохранено");
      onDone(r);
    } catch (e: unknown) {
      if (e instanceof ApiError && e.status === 409) {
        message.warning("Оценка или заявка изменились. Проверьте актуальную карточку и примите решение заново.");
        onStale();
      } else {
        const data = e instanceof ApiError ? e.data : null;
        const codes = data && typeof data === "object" && "override_reasons" in data && Array.isArray(data.override_reasons) ? data.override_reasons : [];
        message.error((e instanceof Error ? e.message : "Не удалось сохранить решение") +
          (codes.length ? ": " + codes.map(code => overrideLabels[String(code)] ?? String(code)).join("; ") : ""));
      }
    } finally { lock.current = false; setBusy(false); }
  };

  const init = stage === "committee" && last
    ? { outcome: undefined, amount: last.amount, term_months: last.term_months, rate: last.rate }
    : { outcome: undefined, amount: sc?.rec_amount ?? c.application.amount, term_months: sc?.rec_term ?? c.application.term_months,
        rate: sc?.rec_rate ?? c.application.base_rate };

  return (
    <Modal open title={stage === "committee" ? "Решение кредитного комитета" : "Решение по заявке"} onCancel={onClose}
           okText="Сохранить решение" confirmLoading={busy} onOk={() => form.submit()} width={620} destroyOnClose>
      <Typography.Paragraph type="secondary">
        Рекомендация системы: <Tag color={REC_COLORS[sc?.recommendation ?? ""]}>{sc?.recommendation_name || "—"}</Tag>
        {sc?.rec_amount != null && sc?.rec_amount !== undefined && `${money(sc?.rec_amount)} руб. на ${sc?.rec_term} мес. под ${num(sc?.rec_rate)} %`}
      </Typography.Paragraph>
      <Form form={form} layout="vertical" disabled={busy} initialValues={init} onFinish={submit}>
        <Form.Item name="outcome" label="Решение" rules={[{ required: true }]}>
          <Radio.Group>
            <Space direction="vertical">
              <Radio value="approve">Одобрить</Radio>
              <Radio value="approve_changed">Одобрить на изменённых условиях</Radio>
              <Radio value="reject">Отказать</Radio>
              {stage === "underwriter" && <Radio value="docs">Запросить дополнительные документы</Radio>}
            </Space>
          </Radio.Group>
        </Form.Item>
        {approve && (
          <Row gutter={12}>
            <Col span={10}>
              <Form.Item name="amount" label="Сумма, руб." rules={[{ required: true }]}>
                <InputNumber min={1} step={10000} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col span={7}>
              <Form.Item name="term_months" label="Срок, мес." rules={[{ required: true }]}>
                <InputNumber min={1} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col span={7}>
              <Form.Item name="rate" label="Ставка, %" rules={[{ required: true }]}>
                <InputNumber min={0.1} max={99} step={0.1} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
          </Row>
        )}
        {proposed && <Alert type="info" style={{ marginBottom: 12 }}
          message={"Предварительный платёж " + num(proposed.monthly_payment, 2) + " руб./мес. · ПДН " + pct(proposed.pdn)}
          description="Расчёт в интерфейсе ориентировочный; сервер проверяет итоговые условия и финансовую базу." />}
        {outcome === "reject" && <Form.Item name="refusal_reason_code" label="Причина для клиента" rules={[{ required: true, message: "Выберите публичную причину" }]}>
          <Select options={Object.entries(refusalLabels).map(([value, label]) => ({ value, label }))} placeholder="Выберите причину" />
        </Form.Item>}
        {overLimit && stage === "underwriter" && (
          <Alert type="warning" showIcon style={{ marginBottom: 12 }}
                 message={`Сумма больше вашего лимита полномочий (${money(limit)} руб.): заявка уйдёт на кредитный комитет`} />
        )}
        <Form.Item name="comment"
                   label={outcome === "docs" ? "Какие документы нужны" : differs ? `Комментарий (внутренний, обязателен, не короче ${minLen} символов)` : "Комментарий (внутренний, не для клиента)"}
                   rules={[
                     { required: outcome === "docs" || differs, message: "Нужен комментарий" },
                     { min: differs ? minLen : 0, message: `Не короче ${minLen} символов` },
                   ]}>
          <Input.TextArea rows={3} showCount maxLength={2000} />
        </Form.Item>
        {differs && comment.length < minLen && (
          <Typography.Text type="warning">Решение отличается от рекомендации системы — обоснуйте его (С-11)</Typography.Text>
        )}
      </Form>
    </Modal>
  );
}

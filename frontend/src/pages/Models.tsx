import { Alert, Button, Card, Table, Tabs, Tag, Typography } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { CartesianGrid, Legend, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { Link } from "react-router-dom";
import { api } from "../api";
import { useAuth } from "../auth";
import { d, dt, MODEL_COLORS, num, pct } from "../format";
import { useAction, useLoad } from "../hooks";
import { psiAvailable, psiLabel, type PsiSeries, type PsiStability } from "../psi";

interface Model {
  id: number;
  version: number;
  name: string;
  status: string;
  status_name: string;
  metrics: any;
  created_at: string;
  created_by: string;
  approved_by: string | null;
  published_at: string | null;
  characteristics: number;
}

interface Breakdown<T> { status: string; rows: T[] }
interface ChannelQuality { segment: string; n: number; bad: number; gini: number; ks: number; brier: number; pd_mean: number; default_rate: number; calibration_shift: number; below_gini_floor: boolean }
interface Mon {
  id?: number;
  created_at?: string;
  stability?: PsiStability;
  period: string;
  version: number;
  n_scored: number;
  psi: number | null;
  psi_status?: string | null;
  ks?: number | null;
  n_matured: number;
  gini: number | null;
  gini_ref: number | null;
  default_rate: number | null;
  alerts: string[];
  pd_monitor?: {
    n: number; n_matured_total: number; pd_mean: number | null; default_rate: number | null;
    brier: number | null; ks?: number | null; predicted_observed_ratio?: number | null; calibration_fit?: { slope: number | null }; adequate_sample: boolean; provenance: string;
    segments?: Breakdown<ChannelQuality> & { min_n: number; min_outcomes: number; gini_floor: number };
    calibration: { risk_class: string; n: number; pd_mean: number | null; default_rate: number | null; deviates: boolean }[];
  } | null;
  overrides?: {
    n_final: number; n_comparable: number; n_override: number; rate: number | null;
    n_commented_override: number; transitions: Record<string, number>;
    issued_outcomes: Record<string, { n: number; bad: number; default_rate: number | null }>;
    issued_period: string[]; as_of: string;
    breakdown?: {
      by_risk_class: Breakdown<{risk_class: string; n: number; n_override: number; rate: number}>;
      by_disagreement: Breakdown<{category: string; n: number}>;
      issued_by_risk_and_category: Breakdown<{risk_class: string; category_changed: boolean; n: number; bad: number; default_rate: number}>;
      min_decisions: number; min_category: number; min_issued: number; min_outcomes: number;
    };
  } | null;
}

function PsiValue({ series, status, value }: { series?: PsiSeries; status?: string | null; value?: number | null }) {
  const resolved = series?.status ?? status;
  const shown = series ? series.value : value;
  return <>{psiAvailable(resolved) ? num(shown, 3) : "—"} <Tag color={resolved === "warning" ? "orange" : resolved === "action" ? "red" : resolved === "normal" ? "green" : "default"}>{psiLabel(resolved)}</Tag></>;
}

/** Методика оценки: версии и мониторинг (ПР 7-8, «Обучить и опубликовать модель», «Мониторить качество модели»). */
export default function Models() {
  const { can } = useAuth();
  const { busy, run } = useAction();
  const models = useLoad(() => api.get<Model[]>("/api/models"));
  const mon = useLoad(() => api.get<Mon[]>("/api/models/monitoring"));
  const published = models.data?.find((m) => m.status === "published");
  // API returns newest ID first within a period. Keep all reports in the
  // table, but never connect different model/reference generations as one PSI.
  const chartVersion = published?.version ?? mon.data?.[0]?.version;
  const latest = new Map<string, Mon>();
  for (const row of mon.data || []) {
    if (row.version === chartVersion && !latest.has(row.period)) latest.set(row.period, row);
  }
  const lastReference = [...latest.values()].find(row => row.stability?.reference)?.stability?.reference;
  const sameReference = (row: Mon) => !!lastReference && JSON.stringify(row.stability?.reference) === JSON.stringify(lastReference);
  const chart = [...latest.values()].reverse().map(row => ({
    ...row,
    psiRetro: sameReference(row) && psiAvailable(row.stability?.retrospective?.status) ? row.stability?.retrospective?.value : null,
    psiActual: sameReference(row) && psiAvailable(row.stability?.actual?.status) ? row.stability?.actual?.value : null,
  }));

  return (
    <>
      <Typography.Title level={3} className="page-title">
        Методика оценки кредитоспособности
      </Typography.Title>
      {published && (
        <Alert type="info" showIcon style={{ marginBottom: 16 }}
               message={`Действует версия ${published.version}: ${published.name}`}
               description={`Опубликована ${d(published.published_at)}. На созревших кредитах: ROC AUC ${num(published.metrics.auc, 3)}, Gini ${num(published.metrics.gini, 3)}, KS ${num(published.metrics.ks, 3)} (выборка ${published.metrics.n ?? "—"}, дефолтов ${published.metrics.bad ?? "—"}). Банковская валидность не подтверждена; показатели демо не являются банковскими. Требование ТЗ: ROC AUC не ниже 0,75.`} />
      )}
      <Card>
        <Tabs
          items={[
            {
              key: "v",
              label: "Версии",
              children: (
                <Table<Model> rowKey="id" size="middle" loading={models.loading} dataSource={models.data || []} pagination={false}
                  columns={[
                    { title: "Версия", dataIndex: "version", render: (v, r) => <Link to={`/models/${r.id}`}>v{v}</Link> },
                    { title: "Название", dataIndex: "name" },
                    { title: "Состояние", dataIndex: "status", render: (v, r) => <Tag color={MODEL_COLORS[v]}>{r.status_name}</Tag> },
                    { title: "ROC AUC", align: "right", render: (_, r) => num(r.metrics.auc, 3) },
                    { title: "Gini", align: "right", render: (_, r) => num(r.metrics.gini, 3) },
                    { title: "KS", align: "right", render: (_, r) => num(r.metrics.ks, 3) },
                    { title: "Выборка", align: "right", render: (_, r) => r.metrics.n ?? "—" },
                    { title: "Создана", render: (_, r) => `${dt(r.created_at)}, ${r.created_by}` },
                  ]} />
              ),
            },
            {
              key: "m",
              label: "Мониторинг (С-15)",
              children: (
                <>
                  <div className="toolbar">
                    <Typography.Text type="secondary">
                      PSI v2 — сдвиг потока уникальных заявок относительно фиксированного эталона (норма &lt;0,10, предупреждение 0,10–0,25, действие &gt;0,25). Ретроспективный пересчёт и сохранённая PD показаны отдельно; отсутствие значения не означает нулевой сдвиг. Gini и KS — качество на кредитах,
                      созревших к концу месяца, при ретроспективной переоценке. Калибровка PD — по сохранённым прогнозам этой версии до выдачи. Разверните строку для анализа калибровки и решений.
                    </Typography.Text>
                    <span className="spacer" />
                    {can("risk_analyst") && (
                      <Button icon={<ReloadOutlined />} loading={busy}
                              onClick={async () => {
                                if (await run(() => api.post("/api/models/monitoring", {}), "Мониторинг за прошлый месяц рассчитан")) mon.reload();
                              }}>
                        Рассчитать за прошлый месяц
                      </Button>
                    )}
                  </div>
                  {chart.length > 0 && (
                    <><Typography.Text type="secondary">График версии v{chartVersion}, последний отчёт каждого месяца; PSI только для последнего совместимого эталона; исторический PSI v1 не включён.</Typography.Text><div style={{ height: 280, marginBottom: 16 }}>
                      <ResponsiveContainer>
                        <LineChart data={chart} margin={{ top: 8, right: 24, left: 0, bottom: 0 }}>
                          <CartesianGrid strokeDasharray="3 3" />
                          <XAxis dataKey="period" />
                          <YAxis domain={[0, "auto"]} />
                          <Tooltip formatter={(v: any) => num(v, 3)} />
                          <Legend />
                          <ReferenceLine y={0.10} stroke="#d48806" strokeDasharray="4 4" label="предупреждение" />
                          <ReferenceLine y={0.25} stroke="#cf1322" strokeDasharray="4 4" label="порог PSI" />
                          <Line type="monotone" dataKey="psiRetro" name="PSI: ретроспективный" stroke="#1f4e8c" strokeWidth={2} connectNulls={false} />
                          <Line type="monotone" dataKey="psiActual" name="PSI: сохранённая PD" stroke="#722ed1" strokeWidth={2} connectNulls={false} />
                          <Line type="monotone" dataKey="gini" name="Gini" stroke="#389e0d" strokeWidth={2} />
                          <Line type="monotone" dataKey="gini_ref" name="Gini при проверке" stroke="#999" strokeDasharray="5 5" dot={false} />
                        </LineChart>
                      </ResponsiveContainer>
                    </div></>
                  )}
                  <Table<Mon> rowKey={(r, index) => String(r.id ?? `${r.period}-${r.version}-${r.created_at ?? ""}-${index}`)} size="small" loading={mon.loading} dataSource={mon.data || []}
                    pagination={{ pageSize: 12 }}
                    expandable={{ expandedRowRender: (r) => {
                      const p = r.pd_monitor, o = r.overrides;
                      const names: Record<string, string> = {
                        approved_as_recommended: "Одобрено по рекомендации",
                        approved_despite_reject: "Одобрено вопреки отказу",
                        approved_other_override: "Одобрено с иной категорией",
                      };
                      return <div style={{ padding: 8 }}>
                        <Typography.Title level={5}>Стабильность потока заявок</Typography.Title>
                        {r.psi_status === "legacy_report" || !r.stability ? <Alert type="info" showIcon style={{ marginBottom: 12 }}
                          message="Историческое значение PSI (не сопоставимо с v2)"
                          description={`Сохранено в прежнем отчёте: ${num(r.stability?.historical_psi ?? r.psi, 3)}. Новый эталон требуется для сопоставимого расчёта.`} /> : <>
                          <Typography.Paragraph>Ретроспективный пересчёт: <PsiValue series={r.stability.retrospective} /> (n = {r.stability.retrospective?.n ?? "—"}). Сохранённая PD: <PsiValue series={r.stability.actual} /> (n = {r.stability.actual?.n ?? "—"}).</Typography.Paragraph>
                          <Typography.Paragraph>Вызовов: {r.stability.calls ?? "—"}; полных: {r.stability.complete_calls ?? "—"}; повторных: {r.stability.repeat_calls ?? "—"}; уникальных заявок: {r.stability.unique ?? "—"}; несовместимых: {r.stability.unscorable ?? "—"}.</Typography.Paragraph>
                          <Typography.Paragraph>Эталон: {r.stability.reference?.period
                            ? `${r.stability.reference.period[0] ?? "начало истории"} — ${r.stability.reference.period[1]} (не включая конец)`
                            : "совместимый эталон недоступен"}.</Typography.Paragraph>
                        </>}
                        <Typography.Title level={5}>Калибровка вероятности дефолта</Typography.Title>
                        {p ? <>
                          <Alert type="info" showIcon style={{ marginBottom: 8 }}
                            message={p.provenance === "demo_or_mixed" ? "Демонстрационные или смешанные данные" : "Происхождение данных не подтверждено"}
                            description="Это диагностика портфеля, а не индивидуальный доверительный интервал. Банковская валидность не подтверждена." />
                          <Typography.Paragraph>
                            Выборка {p.n} из {p.n_matured_total} созревших с признаками; средняя PD {pct(p.pd_mean)}, факт {pct(p.default_rate)}, Brier {num(p.brier, 4)}; наклон {num(p.calibration_fit?.slope, 3)}, KS архивных PD {num(p.ks, 3)}.
                            {!p.adequate_sample && " Недостаточно наблюдений для вывода о качестве."}
                          </Typography.Paragraph>
                          <Table size="small" rowKey="risk_class" pagination={false} dataSource={p.calibration}
                            columns={[
                              {title:"Класс", dataIndex:"risk_class"}, {title:"Кредиты", dataIndex:"n"},
                              {title:"PD прогноз", dataIndex:"pd_mean", render:v=>pct(v)},
                              {title:"90+ факт", dataIndex:"default_rate", render:v=>pct(v)},
                              {title:"Диагностика", dataIndex:"deviates", render:v=>v?<Tag color="orange">расхождение</Tag>:"—"},
                            ]}/>
                          <Typography.Title level={5}>Качество по сохранённому каналу заявки</Typography.Title>
                          {p.segments?.status === "evaluated" ? <Table size="small" rowKey="segment" pagination={false} dataSource={p.segments.rows}
                            columns={[
                              {title:"Канал", dataIndex:"segment", render:(v: string)=>({office:"Офис", online:"Онлайн", unknown:"Неизвестен"} as Record<string,string>)[v] || "Неизвестен"},
                              {title:"Кредиты", dataIndex:"n"}, {title:"90+", dataIndex:"bad"},
                              {title:"Gini", dataIndex:"gini", render:v=>num(v,3)},
                              {title:"KS", dataIndex:"ks", render:v=>num(v,3)}, {title:"Brier", dataIndex:"brier", render:v=>num(v,4)},
                              {title:"PD/факт", render:(_,v: ChannelQuality)=>`${pct(v.pd_mean)} / ${pct(v.default_rate)}`},
                              {title:"Ориентир", dataIndex:"below_gini_floor", render:v=>v?<Tag color="orange">Gini &lt; 0,50</Tag>:"—"},
                            ]}/> : <Typography.Paragraph type="secondary">{p.segments ? "Разбивка скрыта: мало наблюдений или исходов в одной из групп. Скрыты и дополняющие группы." : "Старый отчёт: нет разбивки."}</Typography.Paragraph>}
                          <Typography.Paragraph type="secondary">Сохранённые PD до выдачи; ориентир совпадает с учебным AUC 0,75. Это не сравнение во времени и не оценка справедливости.</Typography.Paragraph>
                        </> : <Typography.Paragraph type="secondary">Старый отчёт. Пересчитайте для новых метрик.</Typography.Paragraph>}
                        <Typography.Title level={5} style={{ marginTop: 16 }}>Решения специалистов и исходы</Typography.Title>
                        {o ? <>
                          <Typography.Paragraph>Отклонение категории решения от рекомендации: {o.n_override} из {o.n_comparable} сопоставимых ({pct(o.rate)}); финальных {o.n_final}. С комментарием: {o.n_commented_override}. Запросы документов и передача комитету исключены.</Typography.Paragraph>
                          {Object.entries(o.transitions).map(([k,v])=><Tag key={k}>{k}: {v}</Tag>)}
                          <Typography.Paragraph style={{ marginTop: 12 }}>Отдельная когорта выданных кредитов {o.issued_period.join(" — ")}, исходы на {o.as_of}. Отказы без выдачи не имеют наблюдаемого дефолта; сравнение не показывает причинный эффект override.</Typography.Paragraph>
                          <Table size="small" rowKey="key" pagination={false}
                            dataSource={Object.entries(o.issued_outcomes).map(([key,v])=>({key,...v}))}
                            columns={[
                              {title:"Группа", dataIndex:"key", render:v=>names[v] || v},
                              {title:"Созревших", dataIndex:"n"}, {title:"90+", dataIndex:"bad"},
                              {title:"Доля", dataIndex:"default_rate", render:v=>pct(v)},
                            ]} />
                          {!!o.breakdown && <>
                            <Typography.Title level={5}>Агрегированные расхождения</Typography.Title>
                            <Typography.Paragraph type="secondary">Класс берётся из однозначной оценки строго до решения с совпадающей рекомендацией; неизвестные не реконструируются. Свободные комментарии не раскрываются.</Typography.Paragraph>
                            {o.breakdown.by_risk_class.status === "evaluated" ? <Table size="small" rowKey="risk_class" pagination={false} dataSource={o.breakdown.by_risk_class.rows}
                              columns={[
                                {title:"Класс", dataIndex:"risk_class", render:v=>v==="unknown"?"Неизвестен":v},
                                {title:"Сопоставимых", dataIndex:"n"}, {title:"Иная категория",dataIndex:"n_override"},
                                {title:"Доля",dataIndex:"rate",render:v=>pct(v)}
                              ]}/> : <Typography.Paragraph type="secondary">Разбивка классов скрыта: недостаточно случаев в группах.</Typography.Paragraph>}
                            {o.breakdown.by_disagreement.status === "evaluated" ? <Table size="small" rowKey="category" pagination={false} dataSource={o.breakdown.by_disagreement.rows}
                              columns={[
                                {title:"Наблюдаемое расхождение", dataIndex:"category", render:(v:string)=>({category_changed:"Иная категория решения", amount_above:"Сумма выше", rate_below:"Ставка ниже", amount_and_rate:"Сумма выше и ставка ниже", same_category:"Та же категория отказа", same_category_no_looser_terms:"Та же категория, без смягчения суммы/ставки", unmatched:"Не сопоставлено"} as Record<string,string>)[v] || "Не сопоставлено"},
                                {title:"Количество", dataIndex:"n"}
                              ]}/> : <Typography.Paragraph type="secondary">Разбивка типов расхождения скрыта: малые группы.</Typography.Paragraph>}
                            <Typography.Title level={5}>Известные исходы по классу и расхождению категории</Typography.Title>
                            {o.breakdown.issued_by_risk_and_category.status === "evaluated" ? <Table size="small" rowKey={v=>`${v.risk_class}-${v.category_changed}`} pagination={false} dataSource={o.breakdown.issued_by_risk_and_category.rows}
                              columns={[
                                {title:"Класс", dataIndex:"risk_class"}, {title:"Иная категория",dataIndex:"category_changed",render:v=>v?"да":"нет"},
                                {title:"Созревших",dataIndex:"n"}, {title:"90+",dataIndex:"bad"}, {title:"Доля", dataIndex:"default_rate",render:v=>pct(v)}
                              ]}/> : <Typography.Paragraph type="secondary">Исходы скрыты: недостаточно сопоставленных выдач. Решения в день выдачи не включены, поскольку время выдачи неизвестно.</Typography.Paragraph>}
                          </>}
                        </> : <Typography.Paragraph type="secondary">Нет данных в старом отчёте.</Typography.Paragraph>}
                      </div>;
                    }}}
                    rowClassName={(r) => (r.alerts.length ? "row-alert" : "")}
                    columns={[
                      { title: "Месяц", dataIndex: "period" },
                      { title: "Версия", dataIndex: "version", render: (v) => `v${v}` },
                      { title: "Оценено заявок", dataIndex: "n_scored", align: "right" },
                      { title: "PSI: ретроспективный", align: "right", render: (_, r) => <PsiValue series={r.stability?.retrospective} status={r.psi_status} value={r.psi} /> },
                      { title: "PSI: сохранённая PD", align: "right", render: (_, r) => <PsiValue series={r.stability?.actual} status={r.psi_status === "legacy_report" ? "legacy_report" : undefined} /> },
                      { title: "Созревших кредитов", dataIndex: "n_matured", align: "right" },
                      { title: "Gini", dataIndex: "gini", align: "right", render: (v) => num(v, 3) },
                      { title: "KS", dataIndex: "ks", align: "right", render: (v) => num(v, 3) },
                      { title: "PD (архив)", render: (_, r) => pct(r.pd_monitor?.pd_mean) },
                      { title: "Brier", render: (_, r) => num(r.pd_monitor?.brier, 4) },
                      { title: "Override", render: (_, r) => pct(r.overrides?.rate) },
                      { title: "Доля 90+", dataIndex: "default_rate", align: "right", render: (v) => pct(v) },
                      { title: "Оповещения", dataIndex: "alerts", render: (v: string[]) => (v.length ? v.join("; ") : "нет") },
                    ]} />
                </>
              ),
            },
          ]}
        />
      </Card>
    </>
  );
}

import { useEffect, useState } from "react";
import { Alert, Button, Card, Space, Table, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import evidence from "../modelComparison.json";

export default function ModelComparison() {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    let current = true;
    fetch("/api/ml/health", { cache: "no-store" })
      .then(async (r) => r.ok && (await r.json()).research_only === true)
      .then((ok) => { if (current) setReady(ok); })
      .catch(() => { if (current) setReady(false); });
    return () => { current = false; };
  }, []);
  return <Space direction="vertical" size="large" style={{ width: "100%" }}>
    <Typography.Title level={3}>Режимы оценки и сравнение моделей</Typography.Title>
    <Alert type="warning" showIcon message="Рабочая скоринговая карта остаётся действующей. ML — исследовательский режим, не принимает кредитные решения." />
    <Card title="Статистический / экспертный режим"><Typography.Paragraph>Опубликованная скоринговая карта, стоп-факторы, ПДН, классы риска и проверка на созревших кредитах.</Typography.Paragraph><Link to="/models"><Button type="primary">Методика оценки</Button></Link></Card>
    <Card title="ML — изолированный режим" extra={<Tag color={ready ? "green" : "default"}>{ready ? "Сервис готов" : "Не подключён"}</Tag>}>
      <Typography.Paragraph>ONNX-инференс с отдельным исследовательским ключом. Исследовательские веса не включены в Git; сервис включается локально по инструкции.</Typography.Paragraph>
      {ready && <Button href="/ml/" target="_blank" rel="noopener noreferrer">Открыть ML-консоль</Button>}
    </Card>
    <Card title="Сравнение на реальных данных ODS">
      <Typography.Paragraph>{evidence.cohort}. {evidence.warning}</Typography.Paragraph>
      <Table rowKey="label" pagination={false} dataSource={evidence.columns} columns={[
        { title: "Модель", dataIndex: "label" },
        { title: "ROC-AUC ↑", dataIndex: "auc", render: (v: number) => v.toFixed(5) },
        { title: "PR-AUC ↑", dataIndex: "pr_auc", render: (v: number) => v.toFixed(5) },
        { title: "Brier ↓", dataIndex: "brier", render: (v: number) => v.toFixed(5) },
      ]} />
      <Typography.Paragraph style={{ marginTop: 16 }}>Последующее масштабирование (другая независимая выборка): XGBoost {evidence.scaling.auc.toFixed(5)}, замороженный ансамбль {evidence.scaling.frozen_auc.toFixed(5)}; преимущество не доказано.</Typography.Paragraph>
      <Alert type="info" message="Прямое сравнение действующей карты с ML требует одинаковых зрелых банковских исходов и замороженных прогнозов обеих моделей. Сценарий предусмотрен; метрики не подменяются." />
    </Card>
    <Card title="Базовая редакция"><Typography.Paragraph>Автономное приложение Flask + SQLite входит в проект (editions/basic/app), запускается отдельно и не использует банковскую БД.</Typography.Paragraph></Card>
  </Space>;
}

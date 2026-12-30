import { lazy, Suspense, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { Avatar, Button, Dropdown, Grid, Layout, Menu, Spin, Typography } from "antd";
import {
  AuditOutlined,
  BankOutlined,
  BarChartOutlined,
  DashboardOutlined,
  DatabaseOutlined,
  ExperimentOutlined,
  FileTextOutlined,
  LogoutOutlined,
  SettingOutlined,
  TableOutlined,
  TeamOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { useAuth } from "./auth";
import Login from "./pages/Login";
const Dashboard = lazy(() => import("./pages/Dashboard"));
const Applications = lazy(() => import("./pages/Applications"));
const ApplicationForm = lazy(() => import("./pages/ApplicationForm"));
const ApplicationCard = lazy(() => import("./pages/ApplicationCard"));
const Models = lazy(() => import("./pages/Models"));
const ModelComparison = lazy(() => import("./pages/ModelComparison"));
const ModelCard = lazy(() => import("./pages/ModelCard"));
const Reports = lazy(() => import("./pages/Reports"));
const Nsi = lazy(() => import("./pages/Nsi"));
const Admin = lazy(() => import("./pages/Admin"));
const Profile = lazy(() => import("./pages/Profile"));
const Clients = lazy(() => import("./pages/Clients"));
const ClientCard = lazy(() => import("./pages/ClientCard"));
const Loans = lazy(() => import("./pages/Loans"));
const DataTables = lazy(() => import("./pages/DataTables"));

const { Sider, Header, Content } = Layout;

interface Item {
  key: string;
  label: string;
  icon: JSX.Element;
  roles: string[];
}

// Пункты меню по ролям (ПР 3, табл. 3.3 «Пользователи»; ПР 7-8, варианты использования)
const STAFF = ["credit_officer", "underwriter", "head", "risk_analyst"];
const ITEMS: Item[] = [
  { key: "/", label: "Главная", icon: <DashboardOutlined />, roles: [] },
  { key: "/applications", label: "Заявки", icon: <FileTextOutlined />, roles: STAFF },
  { key: "/clients", label: "Заёмщики", icon: <TeamOutlined />, roles: STAFF },
  { key: "/loans", label: "Кредитный портфель", icon: <BankOutlined />, roles: STAFF },
  { key: "/models", label: "Методика оценки", icon: <ExperimentOutlined />, roles: ["risk_analyst", "head", "underwriter"] },
  { key: "/model-comparison", label: "Режимы и сравнение", icon: <ExperimentOutlined />, roles: ["risk_analyst", "head", "underwriter"] },
  { key: "/reports", label: "Отчёты", icon: <BarChartOutlined />, roles: ["head", "risk_analyst"] },
  { key: "/nsi", label: "Справочники", icon: <DatabaseOutlined />, roles: [] },
  { key: "/data", label: "Таблицы БД", icon: <TableOutlined />, roles: ["head", "risk_analyst", "admin"] },
  { key: "/admin", label: "Администрирование", icon: <SettingOutlined />, roles: ["admin"] },
  { key: "/audit", label: "Журнал аудита", icon: <AuditOutlined />, roles: ["head"] },
];

export default function App() {
  const { user, ready, logout, can } = useAuth();
  const loc = useLocation();
  const screens = Grid.useBreakpoint();
  const [collapsed, setCollapsed] = useState(false);

  if (!ready) return <Spin fullscreen />;
  if (!user) return <Login />;

  const items = ITEMS.filter((i) => can(...i.roles));
  const selected = items
    .map((i) => i.key)
    .filter((k) => (k === "/" ? loc.pathname === "/" : loc.pathname.startsWith(k)))
    .slice(-1);

  return (
    <Layout style={{ minHeight: "100vh" }}>
      <Sider
        breakpoint="lg"
        collapsedWidth={screens.xs ? 0 : 64}
        collapsible
        collapsed={collapsed}
        onCollapse={setCollapsed}
        width={236}
        style={{ background: "#1a3a66", flexShrink: 0 }}
      >
        <div className="logo">
          <img src="/favicon.svg" alt="" />
          {!collapsed && <span>Кредитный скоринг</span>}
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={selected}
          style={{ background: "#1a3a66" }}
          items={items.map((i) => ({ key: i.key, icon: i.icon, label: <Link to={i.key}>{i.label}</Link> }))}
          onClick={() => screens.xs && setCollapsed(true)}
        />
      </Sider>
      <Layout style={{ minWidth: 0 }}>
        <Header style={{ background: "#fff", padding: "0 16px", display: "flex", alignItems: "center", gap: 12 }}>
          <Typography.Text type="secondary" style={{ flex: 1, overflow: "hidden", whiteSpace: "nowrap" }}>
            СППР оценки кредитоспособности физических лиц
          </Typography.Text>
          <Dropdown
            menu={{
              items: [
                { key: "p", icon: <UserOutlined />, label: <Link to="/profile">Профиль и пароль</Link> },
                { key: "o", icon: <LogoutOutlined />, label: "Выйти", onClick: logout },
              ],
            }}
          >
            <Button type="text" icon={<Avatar size="small" icon={<UserOutlined />} />}>
              {!screens.xs && (
                <span>
                  {user.full_name} · <Typography.Text type="secondary">{user.role_name}</Typography.Text>
                </span>
              )}
            </Button>
          </Dropdown>
        </Header>
        <Content style={{ padding: 24 }}>
          <Suspense fallback={<Spin tip="Загрузка страницы"><div style={{ minHeight: 160 }} /></Spin>}>
          <Routes>
            <Route path="/" element={<Dashboard />} />
            <Route path="/applications" element={<Applications />} />
            <Route path="/applications/new" element={<ApplicationForm />} />
            <Route path="/applications/:id/edit" element={<ApplicationForm />} />
            <Route path="/applications/:id" element={<ApplicationCard />} />
            <Route path="/clients" element={<Clients />} />
            <Route path="/clients/:id" element={<ClientCard />} />
            <Route path="/loans" element={<Loans />} />
            <Route path="/data" element={<DataTables />} />
            <Route path="/model-comparison" element={can("risk_analyst", "head", "underwriter") ? <ModelComparison /> : <Navigate to="/" replace />} />
            <Route path="/models" element={<Models />} />
            <Route path="/models/:id" element={<ModelCard />} />
            <Route path="/reports" element={<Reports />} />
            <Route path="/nsi" element={<Nsi />} />
            <Route path="/admin" element={user.role === "admin" ? <Admin /> : <Navigate to="/" replace />} />
            <Route path="/audit" element={<Admin only="audit" />} />
            <Route path="/profile" element={<Profile />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
          </Suspense>
        </Content>
      </Layout>
    </Layout>
  );
}

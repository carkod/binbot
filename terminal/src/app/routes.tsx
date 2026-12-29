import type { IndexRouteObject, NonIndexRouteObject } from "react-router";
import AutotradePage from "./pages/Autotrade";
import BotDetail from "./pages/BotDetail";
import BotsPage from "./pages/Bots";
import DashboardPage from "./pages/Dashboard";
import FuturesBotDetail from "./pages/FuturesBotDetail";
import GridLadderDetail from "./pages/GridLadderDetail";
import GridLaddersPage from "./pages/GridLadders";
import NotFound from "./pages/NotFound";
import PaperBotDetail from "./pages/PaperBotDetail";
import PaperTradingPage from "./pages/PaperTrading";
import StrategiesPage from "./pages/Strategies";
import SymbolsPage from "./pages/Symbols";
import UserFormPage from "./pages/UserForm";
import UsersPage from "./pages/Users";

interface RouteMetadata {
  name?: string;
  icon?: string;
  link?: string;
  id?: string;
  nav?: boolean;
}
interface AppIndexRoute extends IndexRouteObject, RouteMetadata {}
interface AppNonIndexRoute extends NonIndexRouteObject, RouteMetadata {}
type AppRoute = AppIndexRoute | AppNonIndexRoute;

export const routes: AppRoute[] = [
  {
    index: true,
    link: "/",
    name: "Home",
    icon: "fas fa-chart-simple",
    element: <DashboardPage />,
    id: "dashboard",
    nav: false,
  },
  {
    path: "grid-ladders",
    link: "/grid-ladders",
    name: "Grid Ladders",
    icon: "fas fa-border-all",
    element: <GridLaddersPage />,
    id: "grid-ladders",
    nav: true,
  },
  {
    path: "grid-ladders/:id",
    link: "/grid-ladders/:id",
    name: "View Grid Ladder",
    icon: undefined,
    element: <GridLadderDetail />,
    id: "grid-ladder-detail",
    nav: false,
  },
  {
    path: "bots",
    link: "/bots",
    name: "Bots",
    icon: "fas fa-robot",
    element: <BotsPage />,
    id: "bots",
    nav: true,
  },
  {
    path: "bots/futures/new/:symbol?",
    link: "/bots/futures/new",
    icon: undefined,
    name: "New Futures Bot",
    element: <FuturesBotDetail />,
    id: "new-futures-bot",
    nav: true,
  },
  {
    path: "bots/new/:symbol?",
    link: "/bots/new",
    icon: undefined,
    name: "New Bot",
    element: <BotDetail />,
    id: "new-bot",
    nav: true,
  },
  {
    path: "bots/futures/edit/:id",
    icon: undefined,
    name: "Edit Futures Bot",
    element: <FuturesBotDetail />,
    id: "edit-futures-bot",
    nav: false,
  },
  {
    path: "bots/edit/:id",
    icon: undefined,
    name: "Edit Bot",
    element: <BotDetail />,
    id: "edit-bot",
    nav: false,
  },
  {
    path: "autotrade",
    link: "/autotrade",
    icon: "fas fa-chart-simple",
    name: "Autotrade",
    element: <AutotradePage />,
    id: "autotrade",
    nav: true,
  },
  {
    path: "paper-trading",
    link: "/paper-trading",
    icon: "fas fa-flask",
    name: "Paper Trading",
    element: <PaperTradingPage />,
    id: "paper-trading",
    nav: true,
  },
  {
    path: "paper-trading/:id",
    link: "/paper-trading/:id",
    icon: undefined,
    name: "View Paper Bot",
    element: <PaperBotDetail />,
    id: "paper-bot-detail",
    nav: false,
  },
  {
    path: "strategies",
    link: "/strategies",
    icon: "fas fa-trophy",
    name: "Strategies",
    element: <StrategiesPage />,
    id: "strategies",
    nav: true,
  },
  {
    path: "symbols",
    link: "/symbols",
    icon: "fas fa-ban",
    name: "symbols",
    element: <SymbolsPage />,
    id: "symbols",
    nav: true,
  },
  {
    path: "user",
    link: "/user",
    icon: "fas fa-user",
    name: "User",
    element: <UsersPage />,
    id: "user",
    nav: true,
  },
  {
    path: "user/new",
    link: "/user/new",
    icon: undefined,
    name: "New User",
    element: <UserFormPage mode="new" />,
    id: "new-user",
    nav: false,
  },
  {
    path: "user/edit",
    link: "/user/edit",
    icon: undefined,
    name: "Edit User",
    element: <UserFormPage mode="edit" />,
    id: "edit-user",
    nav: false,
  },
  {
    path: "*",
    element: <NotFound />,
  },
];

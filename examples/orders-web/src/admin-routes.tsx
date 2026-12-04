import { createBrowserRouter } from "react-router-dom";
import AdminHome from "./pages/AdminHome";
import ReportsPage from "./pages/ReportsPage";
export const adminRouter = createBrowserRouter([
  {
    path: "/admin",
    element: <AdminHome />,
    children: [
      { path: "reports", element: <ReportsPage />, loader: () => null },
      { path: "reports/:year", Component: ReportsPage },
    ],
  },
]);

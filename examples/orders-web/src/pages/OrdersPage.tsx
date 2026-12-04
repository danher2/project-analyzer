import { useOrders } from "../hooks/useOrders";
import OrderTable from "../components/OrderTable";
export default function OrdersPage() { const orders = useOrders(); return <OrderTable orders={orders} />; }

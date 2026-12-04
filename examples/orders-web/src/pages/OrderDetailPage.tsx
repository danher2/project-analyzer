import { getOrder, cancelOrder } from "../api/orders";
export default function OrderDetailPage() { getOrder("1"); cancelOrder("1"); return <div/>; }

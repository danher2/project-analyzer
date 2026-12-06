import { useEffect, useState } from "react";
import { getOrder, cancelOrder } from "../api/orders";
import { fetchReport } from "../api/reports";

export default function OrderDetailPage() {
  const [order, setOrder] = useState<unknown>(null);
  useEffect(() => {
    // order and yearly report load at the same time
    Promise.all([getOrder("1"), fetchReport(2026)]).then(([o]) => setOrder(o));
  }, []);
  const onCancel = async () => {
    if (window.confirm("Cancel this order?")) {
      await cancelOrder("1");
    }
  };
  return <div><button onClick={onCancel}>Cancel</button></div>;
}

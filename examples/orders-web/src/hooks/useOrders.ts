import { useEffect, useState } from "react";
import { getOrders } from "../api/orders";
export function useOrders(status?: string) { const [o, s] = useState([]); useEffect(() => { getOrders(status).then(r => s(r.data)); }, [status]); return o; }

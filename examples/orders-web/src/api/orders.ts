import { api } from "./client";
export const getOrders = (status?: string) => api.get(`/api/v1/orders`, { params: { status } });
export const getOrder = (id: string) => api.get(`/api/v1/orders/${id}`);
export const createOrder = (body: unknown) => api.post("/api/v1/orders", body);
export const cancelOrder = (id: string) => api.put(`/api/v1/orders/${id}/cancel`);

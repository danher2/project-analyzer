import axios from "axios";

const BASE = process.env.API_BASE;

export async function pollingServiceCaller(relativePath, params) {
  const res = await axios.get(`${BASE}${relativePath}`, { params });
  return res.data;
}

export const postToService = (relativePath, body) => axios.post(`${BASE}${relativePath}`, body);

export async function fetchReport(year: number) {
  const res = await fetch(`${import.meta.env.VITE_REPORTS_URL}/reports/${year}`);
  return res.json();
}

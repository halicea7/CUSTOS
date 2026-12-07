import api from "./client.js";

export async function listSubmissions(statusFilter, groupId, limit) {
  const params = {};
  if (statusFilter) params.status = statusFilter;
  if (groupId) params.group_id = groupId;
  if (limit) params.limit = limit;
  const res = await api.get("/submissions", { params });
  return res.data;
}

export async function getSubmission(id) {
  const res = await api.get(`/submissions/${id}`);
  return res.data;
}

export async function getSubmissionFindings(id) {
  const res = await api.get(`/submissions/${id}/findings`);
  return res.data;
}

export async function signOff(id, note) {
  const res = await api.post(`/submissions/${id}/signoff`, { note: note || null });
  return res.data;
}

export async function getActiveLlmJobs() {
  const res = await api.get("/submissions/llm-active");
  return res.data.active; // string[]
}

export async function rerunLlm(id) {
  const res = await api.post(`/submissions/${id}/rerun-llm`);
  return res.data;
}

// Code health report (admin-only, advisory): tool metrics plus an LLM verdict on bloat.
export async function getCodeHealth(id) {
  const res = await api.get(`/submissions/${id}/code-health`);
  return res.data;
}

export async function runCodeHealth(id) {
  const res = await api.post(`/submissions/${id}/code-health`);
  return res.data;
}

export async function rescanSubmission(id) {
  const res = await api.post(`/submissions/${id}/rescan`);
  return res.data;
}

export async function getLlmStatus(id) {
  const res = await api.get(`/submissions/${id}/llm-status`);
  return res.data;
}

export async function getLlmRuns(id) {
  const res = await api.get(`/submissions/${id}/llm-runs`);
  return res.data;
}

export async function deleteSubmission(id) {
  await api.delete(`/submissions/${id}`);
}

export async function getQueueOverview(groupId) {
  const res = await api.get("/submissions/overview", { params: groupId ? { group_id: groupId } : {} });
  return res.data;
}

export async function getComparison(id) {
  const res = await api.get(`/submissions/${id}/compare`);
  return res.data;
}

export async function getChains(id) {
  const res = await api.get(`/submissions/${id}/chains`);
  return res.data;
}

export async function getSignoffs(id) {
  const res = await api.get(`/submissions/${id}/signoffs`);
  return res.data;
}

export async function returnSignoff(id, note) {
  const res = await api.post(`/submissions/${id}/signoff/return`, { note });
  return res.data;
}

// Exploitation PoC for one attack chain. Admin-only; generated only on request,
// never automatically, never run by Custos itself.
export async function generateChainPoc(submissionId, chainId) {
  const res = await api.post(`/submissions/${submissionId}/chains/${chainId}/poc`);
  return res.data;
}

export async function getChainPoc(submissionId, chainId) {
  const res = await api.get(`/submissions/${submissionId}/chains/${chainId}/poc`);
  return res.data;
}

export async function clearChainPoc(submissionId, chainId) {
  await api.delete(`/submissions/${submissionId}/chains/${chainId}/poc`);
}

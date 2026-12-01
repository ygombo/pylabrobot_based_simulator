// Thin client for the labsim HTTP API. Every function returns parsed JSON or throws ApiError.

export class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === 'string' ? detail : JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
  }
}

async function request(method, path, body) {
  const options = { method, headers: {} };
  if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(response.status, describe(data?.detail ?? response.statusText));
  }
  return data;
}

// FastAPI 422 details are lists of {loc, msg}; make them readable.
function describe(detail) {
  if (!Array.isArray(detail)) return detail;
  return detail.map((d) => `${(d.loc || []).slice(1).join('.')}: ${d.msg}`).join('; ');
}

export const api = {
  meta: () => request('GET', '/api/meta'),
  definitions: () => request('GET', '/api/definitions'),
  createDefinition: (definition) => request('POST', '/api/definitions', definition),
  deleteDefinition: (id) => request('DELETE', `/api/definitions/${id}`),
  labs: () => request('GET', '/api/labs'),
  lab: (id) => request('GET', `/api/labs/${id}`),
  createLab: (name, template) => request('POST', '/api/labs', { name, template }),
  saveLab: (lab) => request('PUT', `/api/labs/${lab.id}`, lab),
  deleteLab: (id) => request('DELETE', `/api/labs/${id}`),
  importLab: (pkg) => request('POST', '/api/labs/import', pkg),
  exportUrl: (id) => `/api/labs/${id}/export`,
  validate: (lab) => request('POST', '/api/layout/validate', lab),
  measure: (lab, a, b) => request('POST', '/api/layout/measure', { lab, a, b }),
  place: (lab, definitionId, near) =>
    request('POST', '/api/layout/place', { lab, definition_id: definitionId, near }),
};

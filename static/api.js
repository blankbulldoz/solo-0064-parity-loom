export async function call(path, body) {
  const options = body === undefined ? {} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)};
  const response = await fetch(`/loom-api/${path}`, options);
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.message);
    error.code = result.error;
    error.details = result.details;
    throw error;
  }
  return result;
}

export function values(form) {
  return Object.fromEntries(new FormData(form));
}

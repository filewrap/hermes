export interface Operation {
  method: string;
  path: string;
  summary: string;
  description: string;
  responses: string[];
}
const methods = ["get", "post", "put", "patch", "delete", "head", "options", "trace"];
function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
const text = (value: unknown) => typeof value === "string" ? value.trim() : "";

export function referenceModel(schema: unknown) {
  if (!record(schema) || !text(schema.openapi) || !record(schema.paths)) {
    throw new Error("This server did not return an OpenAPI reference.");
  }
  const operations: Operation[] = [];
  for (const [path, item] of Object.entries(schema.paths)) {
    if (!path.startsWith("/") || !record(item)) continue;
    for (const method of methods) {
      const op = item[method];
      if (!record(op)) continue;
      operations.push({
        method: method.toUpperCase(), path,
        summary: text(op.summary), description: text(op.description),
        responses: record(op.responses) ? Object.keys(op.responses) : [],
      });
    }
  }
  return operations;
}

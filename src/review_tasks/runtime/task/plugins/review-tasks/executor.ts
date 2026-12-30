import { spawn } from "node:child_process"
import { isAbsolute } from "node:path"

const pythonExecutable: string = __REVIEW_TASKS_PYTHON__
const pythonArguments = ["-P", "-X", "utf8", "-m", "review_tasks._tool_host"]

const types = ["string", "boolean", "integer", "number", "null", "array", "object"] as const
type JsonType = (typeof types)[number]

export interface FieldSchema {
  type?: JsonType
  properties?: Record<string, FieldSchema>
  required?: string[]
  items?: FieldSchema
  anyOf?: FieldSchema[]
  enum?: unknown[]
  const?: unknown
  additionalProperties?: boolean | FieldSchema
}

export interface ResultFields {
  properties: Record<string, FieldSchema>
  required: string[]
}

export function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
}

function isRequiredList(value: unknown, properties: object): value is string[] {
  return Array.isArray(value) && new Set(value).size === value.length &&
    value.every(key => typeof key === "string" && Object.hasOwn(properties, key))
}

function isFieldSchema(value: unknown): value is FieldSchema {
  if (!isObject(value) || "$ref" in value) return false
  if ("anyOf" in value && (!Array.isArray(value.anyOf) || value.anyOf.length === 0 ||
    !value.anyOf.every(isFieldSchema))) return false
  if ("enum" in value && (!Array.isArray(value.enum) || value.enum.length === 0)) return false
  if ("additionalProperties" in value && typeof value.additionalProperties !== "boolean" &&
    !isFieldSchema(value.additionalProperties)) return false
  if (value.type !== undefined && !types.some(type => type === value.type)) return false
  if (value.type === "array" && !isFieldSchema(value.items)) return false
  if (value.type === "object") {
    const properties = value.properties === undefined ? {} : value.properties
    return isObject(properties) && Object.values(properties).every(isFieldSchema) &&
      (value.required === undefined || isRequiredList(value.required, properties))
  }
  return value.type !== undefined || "anyOf" in value || "enum" in value || "const" in value
}

export function isInputSchema(value: unknown): value is FieldSchema & { type: "object" } {
  return isFieldSchema(value) && value.type === "object" &&
    value.properties !== undefined && value.additionalProperties === false
}

export function isResultFields(value: unknown): value is ResultFields {
  return isObject(value) && isObject(value.properties) &&
    !Object.hasOwn(value.properties, "ok") && !Object.hasOwn(value.properties, "operation") &&
    Object.values(value.properties).every(isFieldSchema) &&
    isRequiredList(value.required, value.properties)
}

function matches(value: unknown, schema: FieldSchema): boolean {
  if (schema.anyOf && !schema.anyOf.some(option => matches(value, option))) return false
  if (schema.enum && !schema.enum.includes(value)) return false
  if (Object.hasOwn(schema, "const") && schema.const !== value) return false
  switch (schema.type) {
    case "array":
      return Array.isArray(value) && value.every(item => matches(item, schema.items!))
    case "object": {
      if (!isObject(value)) return false
      const { properties = {}, required = [], additionalProperties = true } = schema
      return matchesFields(value, properties, required) && Object.entries(value).every(([key, item]) =>
        Object.hasOwn(properties, key) ||
        (typeof additionalProperties === "boolean" ? additionalProperties : matches(item, additionalProperties)))
    }
    case "integer":
      return Number.isInteger(value)
    case "number":
      return Number.isFinite(value)
    case "null":
      return value === null
    case undefined:
      return true
    default:
      return typeof value === schema.type
  }
}

function matchesFields(
  value: Record<string, unknown>,
  properties: Record<string, FieldSchema>,
  required: string[],
): boolean {
  return required.every(key => Object.hasOwn(value, key)) &&
    Object.entries(properties).every(([key, schema]) => !Object.hasOwn(value, key) || matches(value[key], schema))
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

export function checkCancellation(signal: AbortSignal): void {
  if (signal.aborted) throw new Error("Вызов инструмента ревью прерван.")
}

interface ProcessResult {
  exitCode: number | null
  exitSignal: NodeJS.Signals | null
  stdout: string
  stderr: string
  pipeError?: Error
}

async function runPython(cwd: string, request: string, signal: AbortSignal): Promise<ProcessResult> {
  checkCancellation(signal)
  if (!isAbsolute(pythonExecutable)) throw new Error("В ресурсах задачи отсутствует абсолютный путь к Python.")
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !["PYTHONPATH", "PYTHONHOME"].includes(key.toUpperCase())))

  return new Promise((resolve, reject) => {
    const child = spawn(pythonExecutable, pythonArguments, {
      cwd,
      env,
      shell: false,
      windowsHide: true,
      stdio: "pipe",
    })
    const stdout: string[] = []
    const stderr: string[] = []
    let childError: Error | undefined
    let pipeError: Error | undefined
    const rememberPipeError = (error: Error) => { pipeError ??= error }
    const stop = () => { child.kill("SIGKILL") }

    child.stdout.setEncoding("utf8").on("data", chunk => stdout.push(chunk)).on("error", rememberPipeError)
    child.stderr.setEncoding("utf8").on("data", chunk => stderr.push(chunk)).on("error", rememberPipeError)
    child.stdin.on("error", rememberPipeError)
    child.on("error", error => { childError = error })
    child.once("close", (exitCode, exitSignal) => {
      signal.removeEventListener("abort", stop)
      if (childError && child.pid === undefined) {
        reject(childError)
      } else {
        resolve({
          exitCode,
          exitSignal,
          stdout: stdout.join(""),
          stderr: stderr.join(""),
          pipeError: childError ?? pipeError,
        })
      }
    })
    signal.addEventListener("abort", stop, { once: true })
    if (signal.aborted) stop()
    child.stdin.end(request, "utf8")
  })
}

function parseResponse(stdout: string): Record<string, unknown> | undefined {
  try {
    const response: unknown = JSON.parse(stdout)
    return isObject(response) ? response : undefined
  } catch {
    return undefined
  }
}

export async function executeOperation(
  directory: string,
  contractVersion: number,
  operation: string,
  args: unknown,
  resultFields: ResultFields,
  signal: AbortSignal,
  codemode: boolean,
) {
  const request = JSON.stringify({ contractVersion, operation, arguments: args })
  const result = await runPython(directory, request, signal).catch(error => {
    checkCancellation(signal)
    throw new Error(`${operation}: не удалось запустить исполнитель Python. ${message(error)}`, { cause: error })
  })
  checkCancellation(signal)

  const { exitCode, exitSignal, stdout, stderr, pipeError } = result
  const output = parseResponse(stdout)
  const fail = (reason: string): never => {
    const termination = exitCode === null ? `Сигнал завершения: ${exitSignal}` : `Код завершения: ${exitCode}`
    throw new Error([`${operation}: ${reason}`, termination, stderr.trim()].filter(Boolean).join("\n"))
  }
  if (exitCode !== 0) {
    if (output?.ok === false && output.operation === operation && isObject(output.error) &&
      typeof output.error.code === "string" && typeof output.error.message === "string") {
      const { code, message: errorMessage, details } = output.error
      fail([`[${code}] ${errorMessage}`, details === undefined ? "" : JSON.stringify(details)].filter(Boolean).join("\n"))
    }
    fail("Исполнитель завершился с ошибкой и не вернул корректную диагностику.")
  }
  if (pipeError) fail(`Ошибка обмена данными с Python. ${message(pipeError)}`)
  if (!output || output.ok !== true || output.operation !== operation ||
    !matchesFields(output, resultFields.properties, resultFields.required)) {
    return fail("Некорректный результат исполнителя.")
  }
  if (operation === "stage1-add-candidate" &&
    (typeof output.candidate !== "string" || !/^candidate-[1-9][0-9]*$/.test(output.candidate) ||
      typeof output.changed !== "boolean")) fail("Некорректный результат добавления кандидата.")
  if (operation.startsWith("stage2-") && typeof output.changed !== "boolean") {
    fail("Некорректный признак изменения результата Stage 2.")
  }
  if (operation.startsWith("stage2-upsert-") &&
    (!isObject(args) || typeof output.candidate !== "string" || output.candidate !== args.candidate)) {
    fail("Результат Stage 2 относится к другому кандидату.")
  }

  const { ok, operation: completed, warnings, ...fields } = output
  const summary = typeof fields.text === "string" ? fields.text : JSON.stringify(fields, null, 2)
  const notices = Array.isArray(warnings) && warnings.length > 0
    ? `Предупреждения:\n${warnings.map(warning => `- ${warning}`).join("\n")}`
    : ""
  return {
    output,
    content: codemode ? `${operation} выполнена.` : [summary, notices, `Код завершения: ${exitCode}`].filter(Boolean).join("\n\n"),
    metadata: { exitCode, ...(stderr ? { stderr } : {}) },
  }
}

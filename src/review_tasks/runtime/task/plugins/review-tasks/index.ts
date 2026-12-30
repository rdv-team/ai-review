import { Plugin } from "@opencode/plugin"
import { readFile, realpath } from "node:fs/promises"
import { dirname, isAbsolute, join, relative, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import {
  checkCancellation,
  executeOperation,
  isInputSchema,
  isObject,
  isResultFields,
} from "./executor.ts"

const namespace = "review_tasks"
const catalogUrl = new URL("./tools.json", import.meta.url)
const modulePath = fileURLToPath(import.meta.url)
const contractVersion = 1
const adminOperations = new Set(["init", "prefix-config", "local-service"])

async function loadCatalog() {
  const invalid = (reason: string): never => {
    throw new Error(`Каталог review-tasks tools.json: ${reason} Обновите ресурсы задачи штатным init.`)
  }
  let catalog: unknown
  try {
    catalog = JSON.parse(await readFile(catalogUrl, "utf8"))
  } catch (error) {
    return invalid(error instanceof Error ? error.message : String(error))
  }
  if (!isObject(catalog) || catalog.contractVersion !== contractVersion) {
    return invalid("Версия контракта не поддерживается.")
  }
  const { context, tools } = catalog
  if (!isObject(context) || typeof context.task !== "string" || !context.task.trim() ||
    typeof context.report !== "string" || !/^review-report-[a-z0-9-]*\.md$/.test(context.report) ||
    !Array.isArray(tools) || tools.length !== 26) {
    return invalid("Неверный контекст задачи или список инструментов.")
  }
  const operations = new Set<string>()
  const names = new Set<string>()
  const entries = tools.map(tool => {
    if (!isObject(tool)) return invalid("Описание инструмента должно быть объектом.")
    const { operation, name, description, inputSchema, resultFields } = tool
    if (typeof operation !== "string" || !/^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/.test(operation) ||
      adminOperations.has(operation) ||
      typeof name !== "string" || name !== operation.replaceAll("-", "_") ||
      operations.has(operation) || names.has(name) ||
      typeof description !== "string" || !description.trim() ||
      !isInputSchema(inputSchema) || !isResultFields(resultFields)) {
      return invalid(`Некорректное или повторяющееся описание ${String(operation)}.`)
    }
    operations.add(operation)
    names.add(name)
    return { operation, name, description, inputSchema, resultFields }
  })
  return { context: { task: context.task, report: context.report }, entries }
}

async function taskDirectory(locationDirectory: string, sessionDirectory: string): Promise<string> {
  if (!isAbsolute(locationDirectory) || !isAbsolute(sessionDirectory)) {
    throw new Error("Не удалось определить абсолютный каталог задачи для вызова инструмента ревью.")
  }
  const [pluginFile, location, session] = await Promise.all([
    realpath(modulePath),
    realpath(locationDirectory),
    realpath(sessionDirectory),
  ])
  const directory = resolve(dirname(pluginFile), "..", "..", "..")
  const expected = join(directory, ".opencode", "plugins", "review-tasks", "index.ts")
  if (relative(expected, pluginFile) || relative(directory, location) || relative(directory, session)) {
    throw new Error("Каталог сессии OpenCode не совпадает с каталогом задачи плагина review-tasks.")
  }
  return directory
}

export default Plugin.define({
  id: "review-tasks",
  async setup(ctx) {
    const { context, entries } = await loadCatalog()
    await ctx.tool.transform(editor => {
      editor.namespace({
        name: namespace,
        description: "Контекст кода, кандидаты Stage 1, решения Stage 2, отчёт, состояние и память ревью.",
      })
      for (const { operation, name, description, inputSchema, resultFields } of entries) {
        editor.add({
          name,
          description,
          input: inputSchema,
          output: {
            type: "object",
            properties: { ok: { type: "boolean" }, operation: { type: "string" }, ...resultFields.properties },
            required: ["ok", "operation", ...resultFields.required],
            additionalProperties: true,
          },
          options: { namespace, codemode: true },
          execute: async (args, call) => {
            const { signal } = call
            checkCancellation(signal)
            const session = await ctx.session.get({ sessionID: call.sessionID }, { signal })
            const directory = await taskDirectory(ctx.location.directory, session.location.directory)
            checkCancellation(signal)
            const resource = operation === "render-review-report" ? context.report : context.task
            await ctx.permission.assert({
              sessionID: call.sessionID,
              agent: call.agent,
              source: { type: "tool", messageID: call.messageID, id: call.id },
              action: `${namespace}_${name}`,
              resources: [resource],
            })
            return executeOperation(directory, contractVersion, operation, args, resultFields, signal, call.codemode === true)
          },
        })
      }
    })
  },
})

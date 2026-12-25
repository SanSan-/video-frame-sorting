import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";

const staticDir = new URL("../frame_sorter/web/static/", import.meta.url);
const html = readFileSync(new URL("index.html", staticDir), "utf8");
const elements = new Map();
for (const [, id] of html.matchAll(/\bid="([^"]+)"/gu)) {
  elements.set(id, Object.assign(new EventTarget(), {value: "", dataset: {}, textContent: ""}));
}
globalThis.document = {querySelector: (selector) => elements.get(selector.slice(1))};
globalThis.window = new EventTarget();

const streams = [];
globalThis.EventSource = class {
  constructor(path) {
    this.path = path;
    this.closed = false;
    streams.push(this);
  }

  close() {
    this.closed = true;
  }

  send(id, event) {
    this.onmessage({lastEventId: String(id), data: JSON.stringify(event)});
  }
};

// Повторное подключение запускается самим тестом, без ожидания по часам.
const timers = new Set();
globalThis.setTimeout = (callback) => {
  const timer = () => callback();
  timers.add(timer);
  return timer;
};
globalThis.clearTimeout = (callback) => timers.delete(callback);

const requests = [];
let folder = "C:/frames";
let workflow = {actions: {analyze: true}};
let job = {active: false};
globalThis.fetch = async (path) => {
  requests.push(path);
  const body = path === "/api/refresh" || path === "/api/pick" ? {folder, workflow} : job;
  return {ok: true, json: async () => structuredClone(body)};
};

async function click(id) {
  const button = elements.get(id);
  assert.equal(button.disabled, false);
  button.dispatchEvent(new Event("click"));
  await setImmediate();
}

async function warnings() {
  const first = ["Метаданные из <другого> каталога.", "Проверьте план."];
  workflow.warnings = first;
  await click("pick");
  const messages = elements.get("workflowWarnings");
  assert.ok(messages, "Нет области предупреждений");
  assert.ok(!messages.hidden);
  assert.equal(messages.textContent, first.join("\n"));
  workflow.warnings = ["Устаревшая версия плана."];
  await click("refresh");
  assert.equal(messages.textContent, workflow.warnings[0]);
  const input = elements.get("folder");
  input.value = "C:/other";
  input.dispatchEvent(new Event("input"));
  assert.equal(messages.textContent, "");
  await click("pick");
  assert.equal(messages.textContent, workflow.warnings[0]);
  folder = "C:/other";
  workflow.warnings = [];
  await click("pick");
  assert.equal(messages.textContent, "");
}

async function checkStage(count, button, label) {
  const states = ["analysis", "rename", "rebuild"].map((key, index) => {
    if (index < count) return [key, {state: "completed"}];
    return [key, {state: index === count ? "ready" : "blocked"}];
  });
  workflow = {stages: Object.fromEntries(states), actions: {[button]: true}};
  await click("pick");
  assert.equal(elements.get("workflowSummary").textContent, `Подтверждено этапов: ${count} из 3`);
  assert.equal(elements.get(button).textContent, label);
  assert.equal(elements.get(button).disabled, false);
}

const jobId = "a".repeat(32);

async function reconnect() {
  const [original] = streams;
  assert.equal(original.path, `/api/stream/${jobId}?cursor=8`);
  original.send(9, {type: "log", message: "номер 9"});
  original.onmessage({lastEventId: "10", data: "{"});
  original.send(10, {type: "log", job_id: "b".repeat(32), message: "чужая задача"});
  original.onerror();
  original.onerror();
  assert.ok(original.closed);
  assert.equal(timers.size, 1);
  const [retry] = timers;
  timers.delete(retry);
  job.latest_event_id = 11;
  await retry();
  assert.equal(streams.length, 2);
  const resumed = streams[1];
  assert.equal(resumed.path, `/api/stream/${jobId}?cursor=9`);
  original.send(10, {type: "log", message: "запоздалое событие"});
  original.onerror();
  resumed.send(9, {type: "log", message: "номер 9"});
  resumed.send(10, {type: "log", message: "номер 10"});
  resumed.send(11, {type: "log", message: "номер 11"});
  const log = elements.get("log").textContent;
  assert.deepEqual(log.match(/номер \d+/gu), ["номер 9", "номер 10", "номер 11"]);
  assert.doesNotMatch(log, /запоздалое|чужая задача/u);
  assert.deepEqual(requests, ["/api/active-job", "/api/refresh"]);
  assert.equal(timers.size, 0);
}

function delayRequest(path) {
  const fetch = globalThis.fetch;
  const started = Promise.withResolvers();
  const result = Promise.withResolvers();
  globalThis.fetch = (url, options) => {
    if (url !== path) return fetch(url, options);
    globalThis.fetch = fetch;
    started.resolve(options);
    return result.promise;
  };
  return {started: started.promise, result};
}

async function changeFolder(returnToFirst, nextFolder = "C:/second") {
  const input = elements.get("folder");
  assert.equal(input.readOnly, false);
  input.value = nextFolder;
  input.dispatchEvent(new Event("input"));
  if (returnToFirst) {
    input.value = folder;
    input.dispatchEvent(new Event("input"));
  }
  folder = input.value;
  input.dispatchEvent(new Event("blur"));
  await setImmediate();
}

async function distinctFolderNames(outcome, nextFolder = "C:/\u212A") {
  folder = "C:/K";
  workflow = {actions: {undo: true, rebuild: true}, warnings: ["Прежний каталог"]};
  await click("pick");
  const previous = {folder, workflow};
  const {started, result} = delayRequest("/api/refresh");
  await click("refresh");
  await started;

  workflow = {actions: {analyze: true}};
  const request = delayRequest("/api/refresh");
  await changeFolder(false, nextFolder);
  assert.equal(elements.get("workflowWarnings").textContent, "");
  assert.equal(elements.get("undo").disabled, true);
  const options = await request.started;
  assert.equal(JSON.parse(options.body).folder, nextFolder);
  request.result.resolve({ok: true, json: async () => ({folder: nextFolder, workflow})});
  await setImmediate();
  assert.equal(elements.get("analyze").disabled, false);
  if (outcome === "error") finishOldRequest(result, outcome);
  else result.resolve({ok: true, json: async () => previous});
  await setImmediate();

  assert.equal(elements.get("folder").value, nextFolder);
  assert.equal(elements.get("workflowWarnings").textContent, "");
  assert.equal(elements.get("undo").disabled, true);
  assert.equal(elements.get("rebuild").disabled, true);
  assert.equal(elements.get("analyze").disabled, false);
  assert.doesNotMatch(elements.get("log").textContent, /Прежняя проверка/u);
}

function finishOldRequest(result, outcome) {
  if (outcome === "error") {
    result.reject(new Error("Прежняя проверка каталога"));
    return;
  }
  const body = {
    folder: "C:/frames", path: "C:/frames/old.mp4", workflow: {warnings: ["Прежний каталог"]},
    job_id: "b".repeat(32), terminal: true, active: false, status: "completed", progress: 100,
  };
  result.resolve({ok: true, json: async () => outcome === "cancel" ? {folder: null} : body});
}

function checkLiveJob(stream, oldLog) {
  assert.equal(elements.get("folder").value, folder);
  assert.equal(elements.get("workflowWarnings").textContent, "");
  assert.equal(stream.closed, false);
  assert.equal(elements.get("analyze").disabled, true);
  assert.equal(elements.get("terminalStatus").textContent, "в работе");
  assert.equal(elements.get("progress").textContent, "44%");
  assert.equal(elements.get("log").textContent, oldLog);
  stream.send(10, {type: "log", message: "номер 10"});
  stream.send(10, {type: "log", message: "повтор"});
  const log = elements.get("log").textContent;
  assert.deepEqual(log.match(/номер \d+/gu), ["номер 9", "номер 10"]);
  assert.doesNotMatch(log, /Прежняя проверка|повтор/u);
  window.dispatchEvent(new Event("pagehide"));
  window.dispatchEvent(new Event("pageshow"));
  assert.equal(streams[1].path, `/api/stream/${jobId}?cursor=10`);
}

async function lateResponse(path, button, outcome, returnToFirst = false) {
  const boot = import(new URL("app.js", staticDir));
  if (button) await boot;
  if (button === "refresh" || button === "pick-original-video") await click("pick");
  const {started, result} = delayRequest(path);
  if (button) await click(button);
  await started;
  await changeFolder(returnToFirst);
  if (path === "/api/pick-video") {
    const status = elements.get("status").textContent;
    finishOldRequest(result, outcome);
    await setImmediate();
    assert.equal(elements.get("original-video").value, "");
    assert.equal(elements.get("status").textContent, status);
    assert.equal(elements.get("analyze").disabled, false);
    assert.doesNotMatch(elements.get("log").textContent, /Прежняя проверка/u);
    return;
  }

  job = {...activeJob(jobId, 8), progress: 44};
  await click("analyze");
  const [stream] = streams;
  stream.send(9, {type: "log", message: "номер 9"});
  const oldLog = elements.get("log").textContent;
  finishOldRequest(result, outcome);
  await boot;
  await setImmediate();
  checkLiveJob(stream, oldLog);
}

async function clearPendingFolder(outcome) {
  const input = elements.get("folder");
  const {started, result} = delayRequest("/api/refresh");
  input.value = folder;
  input.dispatchEvent(new Event("input"));
  input.dispatchEvent(new Event("blur"));
  await started;
  input.value = "";
  input.dispatchEvent(new Event("input"));
  finishOldRequest(result, outcome);
  await setImmediate();

  assert.equal(input.value, "");
  assert.equal(elements.get("workflowSummary").textContent, "Каталог не выбран");
  assert.equal(elements.get("terminalStatus").textContent, "ожидание");
  assert.equal(elements.get("pick").disabled, false);
  assert.equal(elements.get("refresh").disabled, true);
  assert.equal(elements.get("analyze").disabled, true);
  assert.equal(elements.get("workflowWarnings").textContent, "");
  assert.doesNotMatch(elements.get("log").textContent, /Прежняя проверка/u);
}

async function staleAfterUndo() {
  window.confirm = () => true;
  workflow = {actions: {undo: true, rebuild: true}};
  await click("pick");
  assert.equal(elements.get("rebuild").disabled, false);
  job = activeJob(jobId, 8);
  await click("undo");
  job = {...job, status: "completed", active: false, terminal: true};
  const {started, result} = delayRequest("/api/refresh");
  streams[0].send(9, {type: "done", status: "completed"});
  await started;
  result.reject(new Error("Состояние после отмены недоступно"));
  await setImmediate();
  assert.match(elements.get("log").textContent, /Состояние после отмены недоступно/u);
  assert.equal(elements.get("undo").disabled, true);
  assert.equal(elements.get("rebuild").disabled, true);
  workflow = {actions: {analyze: true}};
  await click("refresh");
  assert.equal(elements.get("analyze").disabled, false);
}

async function restoringJob(outcome) {
  job = activeJob(jobId, 8);
  const {started, result} = delayRequest("/api/refresh");
  const boot = import(new URL("app.js", staticDir));
  await started;
  assert.equal(streams.length, 1);
  const [stream] = streams;
  assert.equal(stream.path, "/api/stream/" + jobId + "?cursor=8");
  stream.send(9, {type: "log", message: "номер 9"});
  if (outcome === "restoreDone") {
    job = {...job, status: "completed", active: false, terminal: true};
    stream.send(10, {type: "done"});
    await setImmediate();
    finishOldRequest(result, "success");
    await boot;
    assert.equal(elements.get("workflowWarnings").textContent, "");
    assert.equal(elements.get("analyze").disabled, false);
    return;
  }
  if (outcome === "restoreError") {
    result.reject(new Error("Начальная проверка недоступна"));
  } else {
    elements.get("folder").dispatchEvent(new Event("blur"));
    result.resolve({ok: true, json: async () => ({folder, workflow})});
  }
  await boot;
  await setImmediate();
  assert.equal(streams.length, 1);
  assert.equal(stream.closed, false);
  assert.equal(elements.get("folder").readOnly, true);
  assert.equal(elements.get("analyze").disabled, true);
  assert.equal(elements.get("terminalStatus").textContent, "в работе");
  stream.send(9, {type: "log", message: "повтор"});
  assert.match(elements.get("log").textContent, /номер 9/u);
  assert.doesNotMatch(elements.get("log").textContent, /повтор/u);
  job = {...job, status: "completed", active: false, terminal: true};
  stream.send(10, {type: "done"});
  await setImmediate();
  assert.ok(stream.closed);
  assert.equal(elements.get("analyze").disabled, false);
}

async function automaticRefreshError(body) {
  workflow = {actions: {undo: true, rebuild: true}, warnings: ["Предыдущая проверка"]};
  const {started, result} = delayRequest("/api/refresh");
  await click("pick");
  await started;
  assert.equal(elements.get("undo").disabled, true);
  if (body !== undefined) {
    result.resolve({ok: true, json: async () => body});
  } else {
    result.reject(new Error("Сбой автоматической проверки"));
  }
  await setImmediate();
  assert.equal(elements.get("terminalStatus").textContent, "ошибка");
  assert.equal(elements.get("workflowSummary").textContent, "Требуется обновление");
  assert.equal(elements.get("workflowWarnings").textContent, "");
  for (const action of ["analyze", "rename", "undo", "rebuild"]) {
    assert.equal(elements.get(action).disabled, true);
  }
  workflow = {actions: {rename: true}};
  await click("refresh");
  assert.equal(elements.get("rename").disabled, false);
  assert.equal(elements.get("undo").disabled, true);
}

async function pickVideoAfterRefreshError(field, outcome) {
  const {started, result} = delayRequest("/api/pick-video");
  await click(`pick-${field}`);
  await started;
  elements.get("folder").dispatchEvent(new Event("blur"));
  await setImmediate();
  assert.equal(elements.get("refresh").disabled, true);
  const path = outcome === "success" ? `${folder}/${field}.mp4` : "";
  if (outcome === "error") result.reject(new Error("Диалог недоступен"));
  else result.resolve({ok: true, json: async () => ({path})});
  await setImmediate();
  assert.equal(elements.get("refresh").disabled, false);
  assert.equal(elements.get("pick").disabled, false);
  assert.equal(elements.get(field).value, path);
  assert.equal(elements.get("undo").disabled, true);
  assert.equal(elements.get("rebuild").disabled, true);
}

async function currentRefreshError() {
  workflow = {actions: {undo: true, rebuild: true}};
  await click("pick");
  assert.equal(elements.get("undo").disabled, false);
  const fetchBeforeError = globalThis.fetch;
  globalThis.fetch = async () => { throw new Error("Текущая проверка каталога"); };
  await click("refresh");
  assert.match(elements.get("log").textContent, /Текущая проверка каталога/u);
  assert.equal(elements.get("terminalStatus").textContent, "ошибка");
  assert.equal(elements.get("refresh").disabled, false);
  assert.equal(elements.get("undo").disabled, true);
  assert.equal(elements.get("rebuild").disabled, true);
  globalThis.fetch = fetchBeforeError;
  workflow = {actions: {analyze: true}};
  for (const field of ["original-video", "output-video"]) {
    await pickVideoAfterRefreshError(field, "cancel");
    await pickVideoAfterRefreshError(field, "error");
    await pickVideoAfterRefreshError(field, "success");
  }
  await click("refresh");
  assert.equal(elements.get("analyze").disabled, false);
  assert.equal(elements.get("undo").disabled, true);
  assert.equal(elements.get("rebuild").disabled, true);
}

async function interrupted() {
  const [stream] = streams;
  stream.send(9, {type: "log", message: "номер 9"});
  stream.onerror();
  const [retry] = timers;
  timers.delete(retry);
  await retry();
  const resumed = streams[1];
  assert.equal(resumed.path, `/api/stream/${jobId}?cursor=9`);
  job = {...job, status: "interrupted", active: false, terminal: true,
    latest_event_id: Number.MAX_SAFE_INTEGER, message: "Обработка прервана"};
  resumed.send(job.latest_event_id, {type: "done", status: job.status});
  await setImmediate();
  assert.ok(resumed.closed);
  assert.equal(elements.get("terminalStatus").textContent, "прервано");
  assert.equal(elements.get("analyze").disabled, false);
  resumed.onerror();
  assert.equal(timers.size, 0);
  assert.deepEqual(requests, ["/api/active-job", "/api/refresh", `/api/job/${jobId}`, "/api/refresh"]);
}

async function switchJob() {
  const [first] = streams;
  job = {...job, terminal: true, active: false, status: "completed"};
  first.send(9, {type: "done"});
  await setImmediate();
  assert.ok(first.closed);
  assert.deepEqual(requests.slice(-2), [`/api/job/${jobId}`, "/api/refresh"]);
  first.onerror();
  assert.equal(timers.size, 0);
  job = activeJob("b".repeat(32), 2);
  await click("analyze");
  const second = streams[1];
  assert.equal(second.path, `/api/stream/${job.job_id}?cursor=2`);
  first.send(10, {type: "done"});
  first.onerror();
  second.send(3, {type: "log", message: "Новая задача"});
  await setImmediate();
  assert.equal(second.closed, false);
  assert.match(elements.get("log").textContent, /Новая задача/u);
  assert.equal(timers.size, 0);
}

function leavePage() {
  const [first] = streams;
  first.send(9, {type: "log", message: "номер 9"});
  first.onerror();
  assert.equal(timers.size, 1);
  window.dispatchEvent(new Event("pagehide"));
  assert.equal(timers.size, 0);
  window.dispatchEvent(new Event("pageshow"));
  assert.equal(streams[1].path, `/api/stream/${jobId}?cursor=9`);
  window.dispatchEvent(new Event("pagehide"));
  assert.ok(streams[1].closed);
  streams[1].onerror();
  assert.equal(timers.size, 0);
}

function activeJob(id, cursor) {
  return {job_id: id, folder, active: true, terminal: false, latest_event_id: cursor};
}

const scenarios = {
  warnings,
  distinctFolderSuccess: () => distinctFolderNames("success"),
  distinctFolderError: () => distinctFolderNames("error"),
  distinctSpace: () => distinctFolderNames("success", "C:/K\u00a0"),
  distinctNoBreak: () => distinctFolderNames("error", "C:/K\ufeff"),
  initial: () => checkStage(0, "analyze", "Создать CSV"),
  analyzed: () => checkStage(1, "rename", "Переименовать"),
  sorted: () => checkStage(2, "rebuild", "Собрать MP4"),
  reconnect,
  currentRefreshError,
  failedPickRefresh: () => automaticRefreshError(),
  malformedPickRefresh: () => automaticRefreshError({folder}),
  emptyPickRefresh: () => automaticRefreshError(false),
  invalidActionPickRefresh: () => automaticRefreshError({workflow: {actions: {undo: true, rebuild: "no"}}}),
  staleAfterUndo,
  clearPendingSuccess: () => clearPendingFolder("success"),
  clearPendingError: () => clearPendingFolder("error"),
  interrupted,
  switchJob,
  leavePage,
};

const delayed = {
  lateRefreshError: ["/api/refresh", "refresh", "error"],
  returnToFirst: ["/api/refresh", "refresh", "error", true],
  latePickSuccess: ["/api/pick", "pick", "success"],
  latePickError: ["/api/pick", "pick", "error"],
  latePickCancel: ["/api/pick", "pick", "cancel"],
  latePickCheckSuccess: ["/api/refresh", "pick", "success", true],
  latePickCheckError: ["/api/refresh", "pick", "error"],
  lateInitialSuccess: ["/api/active-job", null, "success"],
  lateInitialError: ["/api/active-job", null, "error"],
  lateVideoSuccess: ["/api/pick-video", "pick-original-video", "success", true],
  lateVideoError: ["/api/pick-video", "pick-original-video", "error"],
};

const scenario = process.argv[2];
if (["restoreError", "restoreOverlap", "restoreDone"].includes(scenario)) {
  await restoringJob(scenario);
} else if (Object.hasOwn(delayed, scenario)) {
  await lateResponse(...delayed[scenario]);
} else {
  if (["reconnect", "switchJob", "leavePage", "interrupted"].includes(scenario)) job = activeJob(jobId, 8);
  await import(new URL("app.js", staticDir));
  await scenarios[scenario]();
}

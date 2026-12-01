"use strict";
// UI-01〜07。APIは同じオリジンで呼び出し、セッションCookieはブラウザに任せる。
// CSRFトークンはGET /api/meから取得。DOMにはtextContentを使いXSSを防ぐ。
let me = null;
let csrf = "";
let documents = [];
let departments = [];
const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const hide = (selector) => $(selector).classList.add("hidden");
const show = (selector) => $(selector).classList.remove("hidden");
function elem(tag, text = "", className = "") {
  const result = document.createElement(tag);
  if (text !== "") result.textContent = String(text);
  if (className) result.className = className;
  return result;
}
function flash(message, error = false) {
  const el = $("#notice");
  el.textContent = message;
  el.classList.toggle("error", error);
  show("#notice");
  el.scrollIntoView({behavior:"smooth", block:"nearest"});
}
function resetFlash() { hide("#notice"); }
async function api(path, options = {}) {
  const method = options.method || "GET";
  const headers = {...(options.headers || {})};
  if (method !== "GET" && method !== "HEAD" && path !== "/api/login") {
    headers["X-CSRF-Token"] = csrf;
  }
  if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.json);
  }
  const response = await fetch(path, {method, headers, body:options.body, credentials:"same-origin"});
  let result;
  try { result = await response.json(); } catch { result = {}; }
  if (!response.ok) {
    if (response.status === 401 && path !== "/api/login") enterGuest();
    throw Error(result.error?.message || `HTTP ${response.status}`);
  }
  return result;
}
function enterGuest() {
  me = null; csrf = "";
  hide("#sidebar"); hide("#logout");
  $$(".pane").forEach(p => p.classList.add("hidden"));
  show("#pane-login"); $("#signed-user").textContent = "";
}
function choosePane(pane) {
  resetFlash();
  $$(".pane").forEach(p => p.classList.add("hidden"));
  show(`#pane-${pane}`);
  $$(".nav-item").forEach(btn => btn.classList.toggle("active",btn.dataset.pane === pane));
  if (pane === "documents") loadDocuments();
  if (pane === "acl" || pane === "access") loadAdminChoices();
  if (pane === "users") loadUsers();
}
async function refreshMe() {
  try {
    me = await api("/api/me"); csrf = me.csrf_token;
    hide("#pane-login"); show("#sidebar"); show("#logout");
    $("#signed-user").textContent = `${me.login_id} ／ ${me.role}`;
    const isAdmin = ["doc_admin", "sys_admin"].includes(me.role);
    $$(".admin-only").forEach(b => b.classList.toggle("hidden",!isAdmin));
    $$(".sys-only").forEach(b => b.classList.toggle("hidden",me.role !== "sys_admin"));
    choosePane("search");
  } catch { enterGuest(); }
}
$("#login-form").addEventListener("submit", async ev => {
  ev.preventDefault(); resetFlash();
  const data = new FormData(ev.target);
  try { await api("/api/login", {method:"POST", json:Object.fromEntries(data.entries())});
    ev.target.reset(); await refreshMe(); }
  catch(e) { flash(e.message, true); }
});
$("#logout").addEventListener("click", async () => {
  try { await api("/api/logout", {method:"POST"}); } catch(e) { flash(e.message,true); }
  enterGuest();
});
$$(".nav-item").forEach(btn => btn.addEventListener("click",()=>choosePane(btn.dataset.pane)));
$("#question-form").addEventListener("submit", async ev => {
  ev.preventDefault(); resetFlash(); hide("#answer-result"); hide("#source-result");
  const button = ev.target.querySelector("button");
  button.disabled = true; button.textContent = "検索しています…（CPUでは時間がかかります）";
  try {
    const question = new FormData(ev.target).get("question");
    const result = await api("/api/questions", {method:"POST", json:{question}});
    $("#answer-status").textContent = result.status === "answered" ? "回答生成完了" :
      result.status === "citation_unverified" ? "出典を確認できません" : "根拠不足";
    $("#answer-status").classList.toggle("warn",result.status !== "answered");
    $("#answer-text").textContent = result.answer;
    $("#request-id").textContent = `リクエストID：${result.request_id}`;
    $("#answer-sources").replaceChildren();
    result.sources.forEach(s => {
      const button = elem("button", `${s.label}：${s.document}（${s.location}）`, "source-row");
      button.type = "button"; button.addEventListener("click",()=>openSource(s.source_id));
      $("#answer-sources").append(button);
    });
    if (!result.sources.length) $("#answer-sources").append(elem("p","引用できる出典はありません。","muted"));
    show("#answer-result");
  } catch(e) { flash(e.message,true); }
  finally { button.disabled = false; button.textContent = "検索して回答する"; }
});
async function openSource(sourceId) {
  try {
    const s = await api(`/api/sources/${encodeURIComponent(sourceId)}`);
    $("#source-meta").textContent = `${s.document} ／ ${s.location} ／ ${s.source_id}`;
    $("#source-excerpt").textContent = s.excerpt;
    $("#source-file").href = `/api/documents/${encodeURIComponent(s.doc_id)}/file`;
    show("#source-result");
  } catch(e) { flash(e.message,true); }
}
$("#close-source").addEventListener("click",()=>hide("#source-result"));
async function loadDocuments() {
  try {
    const result = await api("/api/documents"); documents = result.items;
    const target = $("#doc-list"); target.replaceChildren();
    for (const d of documents) {
      const card = elem("div","","doc-card"); const info = elem("div");
      info.append(elem("strong",d.display_name));
      info.append(elem("small",`${d.doc_id} ・ ${d.status} ・ ${d.current_version_id || "版なし"} ・ ${d.index_state || "未作成"}`));
      info.append(elem("small",d.public_all ? "全社員公開" : `許可部門: ${d.department_ids.join(", ") || "なし"}`));
      const actions = elem("div","","actions");
      const acl = elem("button","公開範囲","button small"); acl.addEventListener("click",async()=>{
        choosePane("acl"); await loadAdminChoices(d.doc_id);
      }); actions.append(acl);
      const update = elem("button","版を更新","button small"); update.addEventListener("click",()=>uploadNewVersion(d.doc_id)); actions.append(update);
      if (d.status === "STOPPED") {
        const publish = elem("button","再公開","button small");publish.addEventListener("click",async()=>{
          if(!confirm("この文書を再公開しますか？ 現在の公開範囲を確認してください。")) return;
          try {await api(`/api/documents/${d.doc_id}/publish`,{method:"POST"});await loadDocuments();flash("再公開しました");}
          catch(e){flash(e.message,true);}
        });actions.append(publish);
      }
      const stop = elem("button","公開停止","button ghost small"); stop.addEventListener("click",async()=>{
        if (!confirm("この文書を公開停止しますか？")) return;
        try { await api(`/api/documents/${d.doc_id}/unpublish`,{method:"POST"}); await loadDocuments(); flash("公開を停止しました"); }
        catch(e) { flash(e.message,true); }
      }); actions.append(stop);
      const del = elem("button","削除","button ghost small"); del.addEventListener("click",async()=>{
        if (!confirm("文書の原本・索引を削除します。元に戻せません。実行しますか？")) return;
        try { await api(`/api/documents/${d.doc_id}`,{method:"DELETE"}); await loadDocuments(); flash("削除しました"); }
        catch(e) { flash(e.message,true); }
      }); actions.append(del);
      card.append(info,actions); target.append(card);
    }
    if (!documents.length) target.append(elem("p","文書はまだ登録されていません。","muted"));
  } catch(e) { flash(e.message,true); }
}
async function uploadNewVersion(docId) {
  const input = document.createElement("input"); input.type = "file"; input.accept = ".pdf,.docx,.xlsx,.txt";
  input.addEventListener("change", async ()=> {
    if (!input.files.length) return;
    const body = new FormData(); body.append("file",input.files[0]);
    try { const result = await api(`/api/documents/${docId}/versions`,{method:"POST",body});
      await loadDocuments(); flash(`版を更新しました: ${result.version_id} / ${result.chunk_count}チャンク`); }
    catch(e) { flash(e.message,true); }
  }); input.click();
}
$("#upload-form").addEventListener("submit", async ev => {
  ev.preventDefault(); resetFlash();
  const file = $("#new-file").files[0]; if (!file) return;
  const button = ev.target.querySelector("button"); button.disabled=true;button.textContent="登録・Embedding作成中…";
  try {
    const body = new FormData();body.append("file",file);
    const result = await api("/api/documents",{method:"POST",body});
    ev.target.reset(); await loadDocuments();
    flash(`登録しました: ${result.doc_id} / ${result.chunk_count}チャンク。続けて公開範囲を設定してください。`);
  } catch(e) { flash(e.message,true); }
  finally { button.disabled=false;button.textContent="登録・索引作成"; }
});
$("#refresh-docs").addEventListener("click",loadDocuments);
function renderChecks(container, name, selected = []) {
  const target = $(container); target.replaceChildren();
  for (const dept of departments.filter(d=>d.is_active)) {
    const label = elem("label"); const checkbox = elem("input");
    checkbox.type="checkbox";checkbox.value=dept.department_id;checkbox.name=name;
    checkbox.checked=selected.includes(dept.department_id);
    label.append(checkbox, document.createTextNode(` ${dept.department_id} ${dept.name}`)); target.append(label);
  }
}
function selectedChecks(container) {return $$(`${container} input:checked`).map(el=>el.value);}
async function loadAdminChoices(docId = "") {
  try {
    const [ds, dep] = await Promise.all([api("/api/documents"),api("/api/departments")]);
    documents=ds.items; departments=dep.items;
    for (const selector of ["#acl-doc","#check-doc"]) {
      const target=$(selector);target.replaceChildren();
      for (const doc of documents) {
        const option=elem("option",`${doc.display_name} (${doc.doc_id})`);option.value=doc.doc_id;target.append(option);
      }
    }
    if (docId) $("#acl-doc").value=docId;
    renderAcl();
    renderChecks("#user-departments","user-department");
  } catch(e) { flash(e.message,true); }
}
function renderAcl() {
  const d = documents.find(d=>d.doc_id === $("#acl-doc").value);
  $("#public-all").checked=!!d?.public_all;
  renderChecks("#acl-departments","acl-department",d?.department_ids || []);
}
$("#acl-doc").addEventListener("change",renderAcl);
$("#acl-form").addEventListener("submit",async ev=>{
  ev.preventDefault(); resetFlash(); const docId=$("#acl-doc").value;if(!docId) return;
  try {
    await api(`/api/documents/${docId}/acl`,{method:"PUT",json:{public_all:$("#public-all").checked,department_ids:selectedChecks("#acl-departments")}});
    await loadAdminChoices(docId);flash("公開範囲を更新しました。次の質問から新しいACLが反映されます。");
  } catch(e) {flash(e.message,true);}
});
$("#access-form").addEventListener("submit",async ev=>{
  ev.preventDefault();resetFlash();const docId=$("#check-doc").value;
  const employee=encodeURIComponent($("#check-employee").value.trim());
  try { const result=await api(`/api/documents/${docId}/access-check?employee_id=${employee}`);
    $("#access-result").textContent=`${result.allowed ? "閲覧可能 ✓" : "閲覧不可 ×"} / 所属: ${result.department_ids.join(", ")||"なし"} / ${result.reason}`;
  } catch(e){flash(e.message,true);}
});
async function loadUsers() {
  try {
    const [users, depts] = await Promise.all([api("/api/users"),api("/api/departments")]);
    departments=depts.items;renderChecks("#user-departments","user-department");
    const target=$("#users-list");target.replaceChildren();
    for(const user of users.items){
      const row=elem("div","","doc-card"), info=elem("div");
      info.append(elem("strong",`${user.login_id} / 社員ID ${user.employee_id}`));
      info.append(elem("small",`user_id=${user.user_id} / ${user.role} / ${user.is_active ? "有効" : "無効"} / 所属: ${user.department_ids.join(", ")||"なし"}`));
      const action=elem("button","所属・状態を変更","button small");action.addEventListener("click",async()=>{
        const ids=prompt("所属部門ID（カンマ区切り、空欄なら所属なし）",user.department_ids.join(","));
        if(ids===null)return;
        const active=confirm("このユーザーを有効にしますか？（キャンセルで無効化）");
        try {await api(`/api/users/${user.user_id}`,{method:"PATCH",json:{department_ids:ids.split(",").map(x=>x.trim()).filter(Boolean),is_active:active}});
          await loadUsers();flash("ユーザー情報を更新しました。既存セッションは失効しています。");}
        catch(e){flash(e.message,true);}
      });row.append(info,action);target.append(row);
    }
  } catch(e){flash(e.message,true);}
}
$("#user-form").addEventListener("submit",async ev=>{
  ev.preventDefault();resetFlash(); const form=new FormData(ev.target);
  const body={login_id:form.get("login_id"),employee_id:form.get("employee_id"),password:form.get("password"),role:form.get("role"),department_ids:selectedChecks("#user-departments")};
  try {const result=await api("/api/users",{method:"POST",json:body});ev.target.reset();await loadUsers();flash(`ユーザーを作成しました。user_id=${result.user_id}`);}
  catch(e){flash(e.message,true);}
});
$("#department-form").addEventListener("submit",async ev=>{
  ev.preventDefault();resetFlash();const body=Object.fromEntries(new FormData(ev.target));
  try {await api("/api/departments",{method:"POST",json:body});ev.target.reset();await loadUsers();flash("部門を追加しました");}
  catch(e){flash(e.message,true);}
});
refreshMe();

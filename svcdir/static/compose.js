// Compose client onboarding planner UI.
// All dynamic content is built through DOM APIs so every value is text-escaped
// by the browser; the page never injects innerHTML.
(function () {
  "use strict";

  var directoryServices = JSON.parse(
    document.getElementById("directory-data").textContent
  );

  var els = {
    uploadForm: document.getElementById("upload-form"),
    file: document.getElementById("config-file"),
    parseStatus: document.getElementById("parse-status"),
    selectorCard: document.getElementById("selector-card"),
    clientSelect: document.getElementById("client-select"),
    wantedList: document.getElementById("wanted-list"),
    forbiddenList: document.getElementById("forbidden-list"),
    planButton: document.getElementById("plan-button"),
    planStatus: document.getElementById("plan-status"),
    resultCard: document.getElementById("result-card"),
    planResult: document.getElementById("plan-result"),
    globalError: document.getElementById("global-error"),
  };

  var parsed = null;

  function el(tag, text, className) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    if (className) {
      node.className = className;
    }
    return node;
  }

  function showError(message, details) {
    els.globalError.textContent = "";
    els.globalError.classList.remove("hidden");
    els.globalError.appendChild(el("div", message));
    if (details && details.length) {
      var list = document.createElement("ul");
      details.forEach(function (d) {
        list.appendChild(el("li", d));
      });
      els.globalError.appendChild(list);
    }
  }

  function clearError() {
    els.globalError.textContent = "";
    els.globalError.classList.add("hidden");
  }

  function setStatus(node, text, ok) {
    node.textContent = text || "";
    node.className = "small " + (ok ? "ok-text" : "muted");
  }

  function postForm(url, formData) {
    return fetch(url, { method: "POST", body: formData }).then(function (resp) {
      return resp.json().then(function (body) {
        return { status: resp.status, body: body };
      });
    });
  }

  // -- step 1: parse -----------------------------------------------------

  els.uploadForm.addEventListener("submit", function (event) {
    event.preventDefault();
    clearError();
    if (!els.file.files.length) {
      showError("请先选择 compose JSON 文件");
      return;
    }
    var data = new FormData();
    data.append("config", els.file.files[0]);
    setStatus(els.parseStatus, "正在解析…");
    postForm("/api/compose/parse", data).then(function (res) {
      if (!res.body.ok) {
        parsed = null;
        els.selectorCard.classList.add("hidden");
        els.resultCard.classList.add("hidden");
        setStatus(els.parseStatus, "");
        showError(res.body.error.message, res.body.error.details);
        return;
      }
      parsed = res.body;
      setStatus(
        els.parseStatus,
        "解析成功：" + parsed.services.length + " 个服务，" +
          parsed.networks.length + " 个网络",
        true
      );
      renderSelectors();
    }).catch(function (err) {
      showError("请求失败：" + err);
    });
  });

  function renderSelectors() {
    els.selectorCard.classList.remove("hidden");
    els.resultCard.classList.add("hidden");

    els.clientSelect.textContent = "";
    parsed.services.forEach(function (svc) {
      var option = el("option", svc.name);
      option.value = svc.name;
      if (svc.network_mode) {
        option.textContent = svc.name + "（network_mode=" + svc.network_mode + "，不可作为客户端）";
        option.disabled = true;
      }
      els.clientSelect.appendChild(option);
    });

    els.wantedList.textContent = "";
    if (!directoryServices.length) {
      els.wantedList.appendChild(el("p", "当前目录为空，无法规划访问目标。", "muted small"));
    }
    directoryServices.forEach(function (row) {
      var label = document.createElement("label");
      var input = document.createElement("input");
      input.type = "checkbox";
      input.name = "wanted_services";
      input.value = row.service;
      label.appendChild(input);
      label.appendChild(el("span", row.service + "  →  " + row.address));
      els.wantedList.appendChild(label);
    });

    els.forbiddenList.textContent = "";
    parsed.services.forEach(function (svc) {
      var label = document.createElement("label");
      var input = document.createElement("input");
      input.type = "checkbox";
      input.name = "forbidden_services";
      input.value = svc.name;
      label.appendChild(input);
      label.appendChild(
        el("span", svc.name + "（网络: " + (svc.networks.join(", ") || "无") + "）")
      );
      els.forbiddenList.appendChild(label);
    });
  }

  // -- step 2: plan ------------------------------------------------------

  els.planButton.addEventListener("click", function () {
    clearError();
    els.resultCard.classList.add("hidden");
    if (!parsed) {
      showError("请先上传并解析 Compose 配置");
      return;
    }
    var wanted = Array.prototype.map.call(
      els.wantedList.querySelectorAll("input:checked"),
      function (i) { return i.value; }
    );
    if (!wanted.length) {
      showError("请至少勾选一个要访问的目录服务");
      return;
    }
    var data = new FormData();
    data.append("config", els.file.files[0]);
    data.append("client", els.clientSelect.value);
    wanted.forEach(function (name) { data.append("wanted_services", name); });
    Array.prototype.forEach.call(
      els.forbiddenList.querySelectorAll("input:checked"),
      function (i) { data.append("forbidden_services", i.value); }
    );
    setStatus(els.planStatus, "正在计算（最多枚举 12 个候选 bridge 网络的组合）…");
    postForm("/api/compose/plans", data).then(function (res) {
      setStatus(els.planStatus, "");
      if (!res.body.ok) {
        var err = res.body.error;
        if (err.code === "no_solution") {
          renderNoSolution(err);
        } else {
          showError(err.message, err.details);
        }
        return;
      }
      renderPlan(res.body);
    }).catch(function (err) {
      setStatus(els.planStatus, "");
      showError("请求失败：" + err);
    });
  });

  // -- step 3: result ----------------------------------------------------

  function renderNoSolution(err) {
    els.resultCard.classList.remove("hidden");
    els.planResult.textContent = "";
    els.planResult.appendChild(el("h3", "无解：" + err.message, "bad-text"));
    if (err.details && err.details.length) {
      var list = document.createElement("ul");
      err.details.forEach(function (d) { list.appendChild(el("li", d)); });
      els.planResult.appendChild(list);
    }
    els.planResult.appendChild(
      el("p", "页面只展示无解原因，不生成覆盖文件。请调整选择或 Compose 配置后重新计算。",
         "muted small")
    );
  }

  function kvTable(rows) {
    var table = document.createElement("table");
    var tbody = document.createElement("tbody");
    rows.forEach(function (pair) {
      var tr = document.createElement("tr");
      tr.appendChild(el("th", pair[0]));
      tr.appendChild(el("td", pair[1], "mono small"));
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    return table;
  }

  function renderPlan(plan) {
    els.resultCard.classList.remove("hidden");
    els.planResult.textContent = "";

    els.planResult.appendChild(
      el("p", "目录版本 v" + plan.directory_version + "（规划时已提交的同一版本读取）",
         "badge")
    );

    var nets = document.createElement("div");
    nets.appendChild(el("h3", "网络方案"));
    nets.appendChild(kvTable([
      ["客户端", plan.client],
      ["客户端原有网络", plan.existing_networks.join(", ") || "（仅隐式 default）"],
      ["新增网络（最少）", plan.added_networks.length
        ? plan.added_networks.join(", ")
        : "无需新增网络，现有网络已满足"],
      ["候选 bridge 网络", plan.candidate_networks.join(", ") || "无"],
      ["隔离网络（禁止共网）", plan.isolated_networks.join(", ") || "无"],
    ]));
    els.planResult.appendChild(nets);

    var addr = document.createElement("div");
    addr.appendChild(el("h3", "各地址对应的服务"));
    var table = document.createElement("table");
    var thead = document.createElement("thead");
    var headRow = document.createElement("tr");
    ["目录服务", "地址 (host:port)", "匹配主机名", "TCP 端口", "指向的 Compose 服务", "经由网络"]
      .forEach(function (h) { headRow.appendChild(el("th", h)); });
    thead.appendChild(headRow);
    table.appendChild(thead);
    var tbody = document.createElement("tbody");
    plan.addresses.forEach(function (a) {
      var tr = document.createElement("tr");
      [a.directory_service, a.address, a.hostname, String(a.port),
       a.matched_service, a.via_networks.join(", ")].forEach(function (v) {
        tr.appendChild(el("td", v, "mono small"));
      });
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    addr.appendChild(table);
    els.planResult.appendChild(addr);

    var actions = document.createElement("div");
    actions.className = "inline";
    var download = document.createElement("a");
    download.className = "button-link";
    download.href = plan.download_url;
    download.textContent = "下载 Compose 覆盖文件（.yml）";
    download.setAttribute("download", "");
    download.addEventListener("click", function (event) {
      // Intercept so a 409 stale-plan response renders in-page instead of
      // downloading a JSON error body as a file.
      event.preventDefault();
      fetch(download.href).then(function (resp) {
        if (resp.ok) {
          return resp.text().then(function (text) {
            var blob = new Blob([text], { type: "application/yaml" });
            var url = URL.createObjectURL(blob);
            var a = document.createElement("a");
            a.href = url;
            a.download = "svcdir-overlay-" + plan.client + ".yml";
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
          });
        }
        return resp.json().then(function (body) {
          showError(body.error.message, body.error.details);
          els.resultCard.classList.add("hidden");
        });
      }).catch(function (err) {
        showError("下载失败：" + err);
      });
    });
    actions.appendChild(download);
    actions.appendChild(
      el("span",
         "覆盖文件与原配置合并后只会为客户端新增网络，原有网络设置及隐式 default 全部保留。",
         "muted small")
    );
    els.planResult.appendChild(actions);
  }
})();

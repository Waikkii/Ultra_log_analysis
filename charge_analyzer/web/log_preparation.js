window.LogPreparation = {
    initialize(data) {
        const byId = id => document.getElementById(id);
        byId("log-preparation").hidden = false;
        if (!data.log_status) return;
        byId("upper-log-preparation").hidden = false;
        byId("kernel-log-preparation").hidden = false;

        const session = data.log_session;
        const picker = byId("capture-select");
        if (session?.captures.length > 1) {
            session.captures.forEach((label, index) => picker.add(new Option(label, index)));
            picker.value = String(session.index);
            byId("capture-picker").hidden = false;
            picker.addEventListener("change", () => {
                if (Number(picker.value) !== session.index) location.assign(`../${picker.value}/`);
            });
            window.addEventListener("pageshow", () => {
                picker.value = String(session.index);
            });
        }

        let status = data.log_status;
        let range = null;
        let statusConnected = Boolean(session);
        let operationConnected = Boolean(session);
        let activeOperation = null;
        let submitting = null;
        let checking = false;
        let pollTimer;
        let refreshId = 0;
        const operations = new Map();
        const decrypt = byId("decrypt-upper");
        const unpack = byId("unpack-kernel");
        const upperStatus = byId("upper-log-status");
        const kernelStatus = byId("kernel-log-status");
        const sessionStatus = byId("log-session-status");
        const actionStatus = byId("log-action-status");
        const upperProgress = byId("upper-log-progress");
        const kernelProgress = byId("kernel-log-progress");

        function setText(node, text) {
            if (node.textContent !== text) node.textContent = text;
        }

        function renderFileCounts() {
            setText(byId("upper-file-count"), status.upper.length.toLocaleString("zh-CN"));
            setText(byId("kernel-file-count"), status.kernel.length.toLocaleString("zh-CN"));
        }

        function progressText(action, label) {
            const operation = operations.get(action);
            if (submitting === action || !operation?.total) return "";
            const failed = operation.failed ? ` · 失败 ${operation.failed} 个` : "";
            return `${label} ${operation.processed} / ${operation.total}${failed}`;
        }

        function render() {
            const running = submitting ?? activeOperation?.action;
            const available = statusConnected && operationConnected && !running && !checking;
            const upperPending = status.upper.filter(log => !log.ready).length;
            let upperLabel = "无上层日志";
            let upperDescription = "未找到符合命名格式的上层日志。";
            if (upperPending) {
                upperLabel = "解密上层日志";
                upperDescription = `有 ${upperPending} 个上层日志待解密。`;
            } else if (status.upper.length) {
                upperLabel = "已全部解密";
                upperDescription = `${status.upper.length} 个上层日志可读取。`;
            }
            setText(decrypt, running === "decrypt-upper" ? "正在解密…" : upperLabel);
            setText(upperStatus, upperDescription);
            setText(upperProgress, progressText("decrypt-upper", "解密进度"));
            decrypt.disabled = !upperPending || !available;

            const matches = range && range.start !== null
                ? status.kernel.filter(log => log.start <= range.end && (log.end === null || log.end > range.start))
                : [];
            const kernelPending = matches.filter(log => !log.ready).length;
            let kernelLabel = "窗口内无内核日志";
            let kernelDescription = "当前分析窗口没有覆盖内核日志。";
            if (range?.start == null) {
                kernelLabel = "解压内核日志";
                kernelDescription = "充电日志没有可用的分析时间窗口。";
            } else if (matches.length) {
                kernelLabel = kernelPending ? "解压内核日志" : "已全部解压";
                kernelDescription = `当前窗口覆盖 ${matches.length} 个内核日志，${kernelPending} 个待解压。`;
            }
            setText(kernelStatus, kernelDescription);
            setText(unpack, running === "unpack-kernel" ? "正在解压…" : kernelLabel);
            setText(kernelProgress, progressText("unpack-kernel", "解压进度"));
            unpack.disabled = !kernelPending || !available;
            picker.disabled = submitting !== null;

            let connectionNotice = "";
            if (!session) {
                connectionNotice = "离线报告显示生成时的日志状态。要处理文件，请通过右键菜单或命令行打开本地分析页。";
            } else if (!operationConnected && activeOperation) {
                connectionNotice = "暂时无法更新日志处理进度，正在重试。";
            } else if (!operationConnected || !statusConnected) {
                connectionNotice = "无法刷新本机日志状态。请重新打开日志分析会话。";
            }
            setText(sessionStatus, connectionNotice);
            sessionStatus.hidden = !connectionNotice;
        }

        async function request(endpoint, options) {
            const response = await fetch(endpoint, {signal: AbortSignal.timeout?.(10_000), ...options});
            const result = await response.json().catch(() => null);
            if (!response.ok) {
                const error = new Error(result?.error || `请求失败（${response.status}）`);
                error.operation = result?.operation;
                throw error;
            }
            if (!result) throw new Error("无法读取本机分析会话的响应。");
            return result;
        }

        async function refresh() {
            const current = ++refreshId;
            try {
                const updated = await request("status");
                if (current !== refreshId) return;
                status = updated;
                renderFileCounts();
                window.LogSearch?.updateStatus(status);
                window.LogSources?.updateStatus(status);
                statusConnected = true;
            } catch {
                if (current !== refreshId) return;
                statusConnected = false;
            }
            render();
        }

        function showActionMessage(message) {
            setText(actionStatus, message);
            actionStatus.hidden = !message;
        }

        async function updateOperation(operation) {
            if (!operation) {
                if (activeOperation) {
                    activeOperation = null;
                    showActionMessage("无法获取上一次日志处理的结果。");
                    await refresh();
                }
                return;
            }

            const previous = operations.get(operation.action);
            const isNew = previous?.id !== operation.id;
            operations.set(operation.action, operation);
            activeOperation = operation.done ? null : operation;
            if (isNew) showActionMessage("");
            if (operation.done && (isNew || !previous.done)) {
                const upper = operation.action === "decrypt-upper";
                const verb = upper ? "解密" : "解压";
                const target = upper ? "上层日志" : "内核日志";
                showActionMessage(operation.error || `已${verb} ${operation.count} 个${target}。`);
                await refresh();
            }
        }

        function scheduleCheck() {
            clearTimeout(pollTimer);
            if (activeOperation) pollTimer = setTimeout(checkOperation, operationConnected ? 250 : 1000);
        }

        async function checkOperation() {
            if (submitting || checking) return;
            clearTimeout(pollTimer);
            checking = true;
            render();
            try {
                const {operation} = await request("operation");
                operationConnected = true;
                await updateOperation(operation);
            } catch {
                operationConnected = false;
            } finally {
                checking = false;
                render();
                scheduleCheck();
            }
        }

        async function submit(action, body) {
            if (submitting || checking || activeOperation) return;
            submitting = action;
            showActionMessage("");
            render();
            let needsCheck = false;
            try {
                const {operation} = await request(action, {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify(body),
                });
                if (!operation) throw new Error("无法获取日志处理进度。");
                await updateOperation(operation);
            } catch (error) {
                if (error.operation) {
                    await updateOperation(error.operation);
                } else {
                    const message = error.name === "TimeoutError" ? "等待服务器响应超时。" : error.message;
                    showActionMessage(message);
                    needsCheck = true;
                    await refresh();
                }
            } finally {
                submitting = null;
                render();
                if (needsCheck) checkOperation();
                else scheduleCheck();
            }
        }

        decrypt.addEventListener("click", () => submit("decrypt-upper", {}));
        unpack.addEventListener("click", () => submit("unpack-kernel", range));

        let rangeRefresh;
        byId("chart-canvas").addEventListener("analysis-window-change", event => {
            range = event.detail;
            render();
            if (session) {
                clearTimeout(rangeRefresh);
                rangeRefresh = setTimeout(() => {
                    if (!submitting && !activeOperation) refresh();
                }, 250);
            }
        });
        if (session) {
            function sync() {
                if (!submitting && !activeOperation) refresh();
                checkOperation();
            }
            window.addEventListener("focus", sync);
            setInterval(sync, 30_000);
            checkOperation();
        }
        render();
        renderFileCounts();
    },
};

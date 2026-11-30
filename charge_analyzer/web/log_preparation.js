window.LogPreparation = {
    initialize(data) {
        if (!data.log_status) return;

        const byId = id => document.getElementById(id);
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
        let connected = Boolean(session);
        let unpacking = false;
        let refreshId = 0;
        const decrypt = byId("decrypt-upper");
        const unpack = byId("unpack-kernel");
        const upperStatus = byId("upper-log-status");
        const kernelStatus = byId("kernel-log-status");
        const sessionStatus = byId("log-session-status");
        const actionStatus = byId("log-action-status");

        function setText(node, text) {
            if (node.textContent !== text) node.textContent = text;
        }

        function render() {
            const upperPending = status.upper.filter(log => !log.ready).length;
            let upperLabel = "无上层日志";
            let upperDescription = "未找到符合命名格式的上层日志。";
            if (upperPending) {
                upperLabel = "解密上层日志";
                upperDescription = `有 ${upperPending} 个上层日志待解密。解密命令待配置。`;
            } else if (status.upper.length) {
                upperLabel = "已全部解密";
                upperDescription = `${status.upper.length} 个上层日志可读取。`;
            }
            setText(decrypt, upperLabel);
            setText(upperStatus, upperDescription);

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
            if (unpacking) kernelLabel = "正在解压…";
            setText(kernelStatus, kernelDescription);
            setText(unpack, kernelLabel);
            unpack.disabled = !kernelPending || !connected || unpacking;
        }

        async function request(endpoint, options) {
            const response = await fetch(endpoint, options);
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）`);
            return result;
        }

        async function refresh() {
            const current = ++refreshId;
            try {
                const updated = await request("status");
                if (current !== refreshId) return;
                status = updated;
                connected = true;
                sessionStatus.hidden = true;
            } catch {
                if (current !== refreshId) return;
                connected = false;
                setText(sessionStatus, "无法刷新本机日志状态。请重新打开日志分析会话。");
                sessionStatus.hidden = false;
            }
            render();
        }

        unpack.addEventListener("click", async () => {
            unpacking = true;
            picker.disabled = true;
            actionStatus.hidden = true;
            render();
            try {
                const result = await request("unpack-kernel", {
                    method: "POST",
                    headers: {"Content-Type": "application/json"},
                    body: JSON.stringify(range),
                });
                setText(actionStatus, result.count ? `已解压 ${result.count} 个内核日志。` : "所选窗口的内核日志已解压。");
            } catch (error) {
                setText(actionStatus, `解压失败：${error.message}`);
            } finally {
                await refresh();
                unpacking = false;
                picker.disabled = false;
                actionStatus.hidden = false;
                render();
            }
        });

        let rangeRefresh;
        byId("chart-canvas").addEventListener("analysis-window-change", event => {
            range = event.detail;
            render();
            if (session) {
                clearTimeout(rangeRefresh);
                rangeRefresh = setTimeout(() => {
                    if (!unpacking) refresh();
                }, 250);
            }
        });
        if (session) {
            window.addEventListener("focus", () => {
                if (!unpacking) refresh();
            });
            setInterval(() => {
                if (!unpacking) refresh();
            }, 30_000);
        } else {
            setText(sessionStatus, "离线报告显示生成时的日志状态。要解压文件，请通过右键菜单或命令行打开本地分析页。");
            sessionStatus.hidden = false;
        }
        render();
        byId("log-preparation").hidden = false;
    },
};

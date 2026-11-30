(() => {
    "use strict";

    const byId = id => document.getElementById(id);
    const number = new Intl.NumberFormat("zh-CN");
    let updateSources;

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    async function request(endpoint, body) {
        const options = {signal: AbortSignal.timeout?.(10_000)};
        if (body !== undefined) {
            options.method = "POST";
            options.headers = {"Content-Type": "application/json"};
            options.body = JSON.stringify(body);
        }
        const response = await fetch(endpoint, options);
        const data = await response.json().catch(() => null);
        if (!response.ok) throw new Error(data?.error || `请求失败（${response.status}）`);
        if (!data) throw new Error("无法读取本机分析会话的响应。");
        return data;
    }

    function appendMatches(node, text, spans) {
        if (!spans.length) {
            node.textContent = text;
            return;
        }
        // The search service reports Python character offsets, including after emoji.
        const characters = Array.from(text);
        let position = 0;
        for (const [start, end] of spans) {
            node.append(characters.slice(position, start).join(""));
            node.append(element("mark", "", characters.slice(start, end).join("")));
            position = end;
        }
        node.append(characters.slice(position).join(""));
    }

    function resultGroup(group, raw) {
        const section = element("section", "log-result-file");
        const heading = element("h3", "log-result-file-heading", group.name);
        if (!raw) heading.append(element("span", "log-result-file-count", `（匹配${number.format(group.matches)}次）`));
        section.append(heading);
        for (const {line, text, spans} of group.rows) {
            const row = element("div", "log-result-line");
            const content = element("span", "log-result-line-text");
            appendMatches(content, text, spans);
            row.append(element("span", "log-result-line-number", number.format(line)), content);
            section.append(row);
        }
        return section;
    }

    function initialize(data) {
        const section = byId("log-search");
        const form = byId("log-search-form");
        const message = byId("log-search-message");
        section.hidden = false;
        if (!data.log_session || !data.log_status) {
            byId("log-search-workspace").hidden = true;
            message.textContent = "请从右键菜单或命令行打开本地分析页，搜索上层和内核日志。";
            message.hidden = false;
            return;
        }

        const query = byId("log-search-query");
        const regex = byId("log-search-regex");
        const matchCase = byId("log-search-case");
        const wholeWord = byId("log-search-word");
        const submit = byId("log-search-submit");
        const browse = byId("log-search-browse");
        const cancel = byId("log-search-cancel");
        const presets = byId("log-search-presets");
        const historySelect = byId("log-search-history");
        const clearHistory = byId("log-search-clear-history");
        const results = byId("log-search-results");
        const pagination = byId("log-search-pagination");
        const prev = byId("log-search-prev");
        const next = byId("log-search-next");
        const pageLabel = byId("log-search-page");
        const fileGroups = ["upper", "kernel"].map(kind => ({
            kind,
            all: byId(`log-search-${kind}-all`),
            list: byId(`log-search-${kind}-list`),
            readyNames: null,
            files: new Map(),
            selectNew: true,
            selection: new Map(),
        }));
        let activeSearch = null;
        let result = null;
        let loadingPage = false;
        let history = [];
        let historyRequest = 0;
        let clearingHistory = false;

        function showMessage(text, error = false) {
            message.textContent = text;
            message.hidden = !text;
            message.classList.toggle("is-error", error);
        }

        function showRequestError(error) {
            showMessage(error.name === "TimeoutError" ? "等待本机分析会话响应超时。" : error.message, true);
        }

        function selectedFiles() {
            return Object.fromEntries(fileGroups.map(group => [
                group.kind, [...group.files.keys()].filter(name => group.files.get(name).checked),
            ]));
        }

        function renderControls() {
            const hasFiles = fileGroups.some(group => group.all.checked || group.all.indeterminate);
            const busy = Boolean(activeSearch) || loadingPage;
            submit.disabled = !hasFiles || busy || clearingHistory;
            browse.disabled = !hasFiles || busy || clearingHistory;
            cancel.hidden = !activeSearch;
            cancel.disabled = !activeSearch?.id || activeSearch.cancelled;
            pagination.hidden = !result || result.pages < 2;
            prev.disabled = busy || !result || result.page === 0;
            next.disabled = busy || !result || result.page + 1 >= result.pages;
            historySelect.disabled = !history.length || clearingHistory;
            clearHistory.disabled = !history.length || clearingHistory || Boolean(activeSearch);
            results.setAttribute("aria-busy", String(busy));
        }

        function renderGroupSelection(group) {
            let selected = 0;
            for (const [name, input] of group.files) {
                input.checked = group.selection.get(name) ?? group.selectNew;
                if (input.checked) selected += 1;
            }
            group.all.disabled = !group.files.size;
            group.all.checked = selected > 0 && selected === group.files.size;
            group.all.indeterminate = selected > 0 && selected < group.files.size;
        }

        for (const group of fileGroups) {
            group.all.addEventListener("change", () => {
                group.selectNew = group.all.checked;
                group.selection.clear();
                renderGroupSelection(group);
                renderControls();
            });
            group.list.addEventListener("change", event => {
                const input = event.target;
                if (group.files.get(input.value) !== input) return;
                if (input.checked === group.selectNew) group.selection.delete(input.value);
                else group.selection.set(input.value, input.checked);
                renderGroupSelection(group);
                renderControls();
            });
        }

        updateSources = status => {
            for (const group of fileGroups) {
                const names = status[group.kind].filter(file => file.ready).map(file => file.name);
                const previous = group.readyNames;
                if (names.length === previous?.length && names.every((name, index) => name === previous[index])) continue;
                group.readyNames = names;
                group.files.clear();
                const rows = names.map(name => {
                    const label = element("label", "log-source-option");
                    const input = element("input");
                    input.type = "checkbox";
                    input.value = name;
                    label.append(input, element("span", "", name));
                    group.files.set(name, input);
                    return label;
                });
                group.list.replaceChildren(...(rows.length ? rows : [element("p", "log-search-empty", "暂无可搜索的日志。")]));
            }
            for (const group of fileGroups) renderGroupSelection(group);
            renderControls();
        };

        const presetEntries = Object.entries(data.view_config?.log_search_presets ?? {});
        presets.replaceChildren(new Option("选择预设", ""), ...presetEntries.map(([name], index) => new Option(name, index)));
        presets.disabled = !presetEntries.length;
        presets.addEventListener("change", () => {
            if (presets.value === "") return;
            query.value = presetEntries[Number(presets.value)][1];
            regex.checked = true;
            presets.value = "";
            query.focus();
        });

        function renderHistory(entries) {
            history = entries;
            historySelect.replaceChildren(new Option("选择历史搜索", ""), ...history.map((entry, index) => {
                const flags = [entry.regex ? "正则" : "普通"];
                if (entry.match_case) flags.push("区分大小写");
                if (entry.whole_word) flags.push("全词");
                return new Option(`${entry.pattern}（${flags.join("、")}）`, index);
            }));
            renderControls();
        }

        historySelect.addEventListener("change", () => {
            if (historySelect.value === "") return;
            const entry = history[Number(historySelect.value)];
            query.value = entry.pattern;
            regex.checked = entry.regex;
            matchCase.checked = entry.match_case;
            wholeWord.checked = entry.whole_word;
            historySelect.value = "";
            query.focus();
        });

        async function refreshHistory() {
            if (clearingHistory) return;
            const current = ++historyRequest;
            try {
                const response = await request("search-history");
                if (current === historyRequest) renderHistory(response.history);
            } catch {
                // Keep existing choices available if the history request fails.
            }
        }

        clearHistory.addEventListener("click", async () => {
            clearingHistory = true;
            ++historyRequest;
            renderControls();
            try {
                const response = await request("search-history", {});
                renderHistory(response.history);
            } catch (error) {
                showRequestError(error);
            } finally {
                clearingHistory = false;
                renderControls();
            }
        });

        function displayPage(search, page) {
            result = {...search, page: page.page};
            const rows = page.groups.map(group => resultGroup(group, search.raw));
            results.replaceChildren(...(rows.length ? rows : [element("p", "log-search-empty",
                search.raw ? "所选日志没有可显示的内容。" : "没有找到匹配的日志。",
            )]));
            results.scrollTop = 0;
            results.scrollLeft = 0;
            pageLabel.textContent = `${number.format(page.page + 1)} / ${number.format(search.pages)}`;
            const summary = search.raw
                ? `共 ${number.format(search.lines)} 行。`
                : `匹配 ${number.format(search.matches)} 次，涉及 ${number.format(search.lines)} 行。`;
            const notices = [summary, search.error, search.historyWarning].filter(Boolean);
            showMessage(notices.join(" "), Boolean(search.error || search.historyWarning));
            renderControls();
        }

        async function startSearch(pattern) {
            if (activeSearch || loadingPage || clearingHistory) return;
            const files = selectedFiles();
            if (!files.upper.length && !files.kernel.length) return;
            const task = {id: null, cancelled: false};
            activeSearch = task;
            showMessage(pattern ? "正在搜索日志…" : "正在读取日志…");
            renderControls();
            try {
                let {search, history_warning: historyWarning} = await request("search-logs", {
                    files, pattern, regex: regex.checked, match_case: matchCase.checked, whole_word: wholeWord.checked,
                });
                task.id = search.id;
                result = null;
                results.replaceChildren(element("p", "log-search-empty", "日志内容将显示在这里。"));
                renderControls();
                if (pattern) refreshHistory();
                while (!search.done && !task.cancelled) {
                    await new Promise(resolve => setTimeout(resolve, 200));
                    if (task.cancelled) return;
                    ({search} = await request(`search-logs/${task.id}`));
                }
                if (task.cancelled) return;
                if (search.error && !search.pages) throw new Error(search.error);
                const page = search.pages
                    ? await request(`search-logs/${task.id}/0`)
                    : {page: 0, groups: []};
                if (!task.cancelled) displayPage({...search, raw: !pattern, historyWarning}, page);
            } catch (error) {
                if (!task.cancelled) showRequestError(error);
            } finally {
                if (!task.cancelled) {
                    activeSearch = null;
                    renderControls();
                }
            }
        }

        async function movePage(change) {
            if (loadingPage || activeSearch || !result) return;
            const index = result.page + change;
            if (index < 0 || index >= result.pages) return;
            loadingPage = true;
            renderControls();
            try {
                const page = await request(`search-logs/${result.id}/${index}`);
                displayPage(result, page);
            } catch (error) {
                showRequestError(error);
            } finally {
                loadingPage = false;
                renderControls();
            }
        }

        cancel.addEventListener("click", async () => {
            const task = activeSearch;
            if (!task?.id || task.cancelled) return;
            task.cancelled = true;
            renderControls();
            try {
                const {search} = await request(`search-logs/${task.id}/cancel`, {});
                showMessage(search.error || "查询已取消。");
            } catch (error) {
                showRequestError(error);
            } finally {
                activeSearch = null;
                renderControls();
            }
        });
        form.addEventListener("submit", event => {
            event.preventDefault();
            startSearch(query.value);
        });
        browse.addEventListener("click", () => startSearch(""));
        prev.addEventListener("click", () => movePage(-1));
        next.addEventListener("click", () => movePage(1));

        updateSources(data.log_status);
        refreshHistory();
    }

    window.LogSearch = {
        initialize,
        updateStatus(status) {
            updateSources?.(status);
        },
    };
})();

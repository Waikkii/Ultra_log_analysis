(() => {
    "use strict";

    const byId = id => document.getElementById(id);
    const number = new Intl.NumberFormat("zh-CN");
    const sliceSize = 64;
    const dataBuffer = 48;
    const rowBuffer = 10;
    const maxScrollHeight = 16_000_000;
    const maxMarksPerLine = 48;
    let updateSources;

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    async function request(endpoint, body, signal) {
        const timeout = AbortSignal.timeout?.(10_000);
        const options = {signal: signal && timeout && AbortSignal.any ? AbortSignal.any([signal, timeout]) : signal ?? timeout};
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

    function appendMatches(node, text, spans, limited) {
        if (!spans?.length) {
            node.textContent = text;
            if (limited) node.title = "此行匹配过多，部分匹配未标出。";
            return;
        }
        let codePoint = 0;
        let offset = 0;
        let span = 0;
        // Convert Python character offsets as needed without copying long lines into arrays.
        function takeCharacters(end) {
            const start = offset;
            while (codePoint < end && offset < text.length) {
                offset += text.codePointAt(offset) > 0xffff ? 2 : 1;
                codePoint += 1;
            }
            return text.slice(start, offset);
        }
        for (let rendered = 0; rendered < maxMarksPerLine && span < spans.length; rendered += 1) {
            let [start, end] = spans[span++];
            while (end > start && spans[span]?.[0] === end && spans[span][1] > end) end = spans[span++][1];
            node.append(takeCharacters(start), element("mark", "", takeCharacters(end)));
        }
        node.append(text.slice(offset));
        if (limited || span < spans.length) node.title = "此行匹配过多，部分匹配未标出。";
    }

    function resultRow(row, raw) {
        if (row.name !== undefined) {
            const heading = element("h3", "log-result-file-heading", row.name);
            if (!raw) heading.append(element("span", "log-result-file-count", `（匹配${number.format(row.matches)}次）`));
            return heading;
        }
        const line = element("div", "log-result-line");
        const content = element("span", "log-result-line-text");
        appendMatches(content, row.text, row.spans, row.spans_limited);
        line.append(element("span", "log-result-line-number", number.format(row.line)), content);
        return line;
    }

    function headerCount(headers, row, slots = 0) {
        let first = 0;
        let after = headers.length;
        while (first < after) {
            const middle = Math.floor((first + after) / 2);
            const start = headers[middle].start - Math.min(middle, slots);
            if (start <= row) first = middle + 1;
            else after = middle;
        }
        return first;
    }

    function virtualizeResults(results, search, {endpoint = `search-logs/${search.id}`, sourcePreview = false} = {}) {
        const rowHeight = Number.parseFloat(getComputedStyle(results).getPropertyValue("--log-result-row-height"));
        const headers = sourcePreview ? [] : search.headers ?? [];
        const raw = sourcePreview || search.raw;
        // The file picker already shows the source name. Skip the API's heading row in that preview.
        const rowOffset = sourcePreview ? 1 : 0;
        const rowCount = search.rows - rowOffset;
        const logicalHeight = rowCount * rowHeight;
        const physicalHeight = Math.min(logicalHeight, maxScrollHeight);
        const compressed = logicalHeight > physicalHeight;
        const spacer = element("div", "log-result-spacer");
        spacer.style.height = `${physicalHeight}px`;
        spacer.setAttribute("aria-hidden", "true");
        const windowRows = element("div", "log-result-window");
        const stack = element("div", "log-result-stack");
        const stackList = element("div", "log-result-stack-list");
        const stackSpacer = element("div", "log-result-stack-spacer");
        const stackWindow = element("div", "log-result-stack-window");
        stackList.setAttribute("role", "region");
        stackList.setAttribute("aria-label", "已滚过的日志文件");
        stackSpacer.setAttribute("aria-hidden", "true");
        stackList.append(stackSpacer, stackWindow);
        stack.append(stackList);
        stack.hidden = true;
        const indicator = element("div", "log-result-viewport-status");
        const indicatorText = element("span");
        indicatorText.setAttribute("role", "status");
        indicator.append(indicatorText);
        indicator.hidden = true;
        results.replaceChildren(...(sourcePreview ? [indicator, spacer, windowRows] : [stack, indicator, spacer, windowRows]));

        const cache = new Map();
        const pending = new Map();
        const errors = new Map();
        const rendered = new Map();
        let frame = 0;
        let settle = 0;
        let viewportHeight = results.clientHeight;
        let stackSlots = readStackSlots();
        let pinnedCount = 0;
        let stackHeight = 0;
        let firstStackHeader = -1;
        let afterStackHeader = -1;
        let logicalTop = 0;
        let physicalTop = results.scrollTop;
        let widest = 0;
        let targetLine = null;
        let keepTargetInView = false;
        let disposed = false;

        function logicalRange() {
            return Math.max(0, logicalHeight - viewportHeight);
        }

        function physicalRange() {
            return Math.max(0, physicalHeight - viewportHeight);
        }

        function queueFrame() {
            if (!frame) frame = requestAnimationFrame(update);
        }

        function readStackSlots() {
            const limit = Number.parseInt(getComputedStyle(results).getPropertyValue("--log-result-stack-max-rows"), 10) || 6;
            return Math.max(1, Math.min(limit, Math.floor(viewportHeight / rowHeight / 3)));
        }

        function drawStackWindow() {
            if (!pinnedCount) {
                stackWindow.replaceChildren();
                firstStackHeader = afterStackHeader = -1;
                return;
            }
            const first = Math.max(0, Math.floor(stackList.scrollTop / rowHeight) - 1);
            const after = Math.min(pinnedCount, Math.ceil((stackList.scrollTop + stackList.clientHeight) / rowHeight) + 1);
            if (first !== firstStackHeader || after !== afterStackHeader) {
                firstStackHeader = first;
                afterStackHeader = after;
                stackWindow.style.top = `${first * rowHeight}px`;
                stackWindow.replaceChildren(...headers.slice(first, after).map(header => resultRow(header, raw)));
            }
            const scrollable = stackList.scrollHeight > stackList.clientHeight;
            stackList.classList.toggle("is-scrollable", scrollable);
            stackList.tabIndex = scrollable || stackList.scrollWidth > stackList.clientWidth ? 0 : -1;
        }

        function updateStack() {
            // A divider joins when it reaches the bottom of the titles already pinned.
            const count = logicalTop > 0 ? headerCount(headers, logicalTop / rowHeight, stackSlots) : 0;
            const height = Math.min(count, stackSlots) * rowHeight;
            if (count === pinnedCount && height === stackHeight) return;
            pinnedCount = count;
            stackHeight = height;
            stack.hidden = !count;
            stackList.style.height = `${height}px`;
            stackSpacer.style.height = `${count * rowHeight}px`;
            results.style.setProperty("--log-result-stack-height", `${height}px`);
            // Remove rows from the previous range before calculating the new scroll end.
            const left = stackList.scrollLeft;
            stackWindow.replaceChildren();
            firstStackHeader = afterStackHeader = -1;
            stackList.scrollTop = count * rowHeight - height;
            drawStackWindow();
            if (count && stackList.clientHeight < height) {
                stackList.scrollTop = stackList.scrollHeight;
                drawStackWindow();
            }
            stackList.scrollLeft = left;
        }

        function scrollTo(top) {
            const travel = logicalRange();
            logicalTop = Math.max(0, Math.min(travel, top));
            // Keep fractional scrollbar movement in the logical offset for very large results.
            results.scrollTop = travel ? (logicalTop / travel) * physicalRange() : 0;
            physicalTop = results.scrollTop;
            queueFrame();
        }

        function targetTop() {
            return (targetLine - 1) * rowHeight - Math.max(0, (viewportHeight - rowHeight) / 2);
        }

        function reveal(sourceLine) {
            if (disposed || !sourcePreview || !Number.isSafeInteger(sourceLine) || sourceLine < 1 || sourceLine > rowCount) return false;
            targetLine = sourceLine;
            keepTargetInView = true;
            errors.delete(Math.floor((sourceLine - 1) / sliceSize) * sliceSize);
            clearTimeout(settle);
            settle = 0;
            scrollTo(targetTop());
            return true;
        }

        function handleScroll() {
            if (results.scrollTop === physicalTop) return;
            keepTargetInView = false;
            physicalTop = results.scrollTop;
            const travel = physicalRange();
            logicalTop = travel ? logicalRange() * Math.max(0, Math.min(1, physicalTop / travel)) : 0;
            clearTimeout(settle);
            settle = setTimeout(() => { settle = 0; queueFrame(); }, 70);
            queueFrame();
        }

        function handleWheel(event) {
            if (event.ctrlKey || event.shiftKey || Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
            if (stackList.contains(event.target) && stackList.classList.contains("is-scrollable")) return;
            const unit = event.deltaMode === 1 ? rowHeight : event.deltaMode === 2 ? viewportHeight : 1;
            const target = Math.max(0, Math.min(logicalRange(), logicalTop + event.deltaY * unit));
            if (target === logicalTop) return;
            event.preventDefault();
            keepTargetInView = false;
            results.scrollLeft += event.deltaX * unit;
            scrollTo(target);
        }

        function handleKey(event) {
            if (stackList.contains(event.target)) return;
            let target;
            const page = Math.max(rowHeight, viewportHeight - rowHeight);
            switch (event.key) {
                case "ArrowUp": target = logicalTop - rowHeight; break;
                case "ArrowDown": target = logicalTop + rowHeight; break;
                case "PageUp": target = logicalTop - page; break;
                case "PageDown": target = logicalTop + page; break;
                case "Home": target = 0; break;
                case "End": target = logicalRange(); break;
                default: return;
            }
            event.preventDefault();
            keepTargetInView = false;
            scrollTo(target);
        }

        function handleDoubleClick(event) {
            if (!(event.target instanceof Element)) return;
            const node = event.target.closest("[data-result-row]");
            if (!node || !windowRows.contains(node)) return;
            const index = Number(node.dataset.resultRow);
            const line = rendered.get(index)?.row?.line;
            const header = headers[headerCount(headers, index) - 1];
            if (!header || !Number.isSafeInteger(line)) return;
            event.preventDefault();
            node.dispatchEvent(new CustomEvent("log-source-reveal", {
                bubbles: true,
                detail: {kind: header.kind, name: header.name, line},
            }));
        }

        async function loadSlice(first) {
            const controller = new AbortController();
            pending.set(first, controller);
            const count = Math.min(sliceSize, rowCount - first);
            const start = first + rowOffset;
            try {
                const slice = await request(`${endpoint}/${start}/${count}`, undefined, controller.signal);
                if (pending.get(first) !== controller) return;
                if (slice.start !== start || slice.rows.length !== count) throw new Error("日志行读取结果不完整。");
                cache.set(first, slice.rows);
            } catch (error) {
                if (pending.get(first) !== controller) return;
                errors.set(first, error.name === "TimeoutError" ? "等待日志行超时。" : error.message);
            }
            pending.delete(first);
            queueFrame();
        }

        function update() {
            frame = 0;
            updateStack();
            const lastPinned = headers[pinnedCount - 1]?.start ?? -1;
            const firstVisible = Math.max(0, Math.min(rowCount - 1, Math.floor((logicalTop + stackHeight) / rowHeight)));
            const afterVisible = Math.min(rowCount, Math.ceil((logicalTop + viewportHeight) / rowHeight));
            const first = Math.max(0, firstVisible - rowBuffer);
            const after = Math.min(rowCount, Math.max(firstVisible + 1, afterVisible) + rowBuffer);
            const top = physicalTop - logicalTop + first * rowHeight;
            windowRows.style.top = `${top}px`;
            if (compressed) windowRows.style.maxHeight = `${physicalHeight - top}px`;

            const firstSlice = Math.floor(Math.max(0, firstVisible - dataBuffer) / sliceSize) * sliceSize;
            const afterSlice = Math.min(rowCount, Math.max(firstVisible + 1, afterVisible) + dataBuffer);
            for (const key of cache.keys()) if (key < firstSlice || key >= afterSlice) cache.delete(key);
            for (const key of errors.keys()) if (key < firstSlice || key >= afterSlice) errors.delete(key);
            for (const [key, controller] of pending) {
                if (key >= firstSlice && key < afterSlice) continue;
                pending.delete(key);
                controller.abort();
            }

            let loading = false;
            let failure = "";
            let changed = false;
            for (const [index, entry] of rendered) {
                if (index >= first && index < after) continue;
                entry.node.remove();
                rendered.delete(index);
                changed = true;
            }
            let reference = windowRows.firstChild;
            for (let index = first; index < after; index += 1) {
                const key = Math.floor(index / sliceSize) * sliceSize;
                const row = cache.get(key)?.[index - key];
                if (index >= firstVisible && index < afterVisible && !row) {
                    if (errors.has(key)) failure ||= errors.get(key);
                    else loading = true;
                }
                const current = rendered.get(index);
                const pinned = row?.name !== undefined && index <= lastPinned;
                const target = row?.line === targetLine;
                if (current && current.row === row) {
                    if (pinned !== current.pinned) {
                        current.node.style.visibility = pinned ? "hidden" : "";
                        current.pinned = pinned;
                    }
                    if (target !== current.target) {
                        current.node.classList.toggle("log-result-target", target);
                        current.target = target;
                    }
                    reference = current.node.nextSibling;
                    continue;
                }
                const node = row ? resultRow(row, raw) : element("div");
                if (pinned) node.style.visibility = "hidden";
                if (target) node.classList.add("log-result-target");
                if (row?.line !== undefined && headers.length) {
                    node.dataset.resultRow = String(index);
                    node.classList.add("is-revealable");
                    node.title = "双击定位到源文件原文";
                }
                if (!row) {
                    node.style.height = `${rowHeight}px`;
                    node.setAttribute("aria-hidden", "true");
                }
                if (current) {
                    reference = current.node.nextSibling;
                    current.node.replaceWith(node);
                } else {
                    windowRows.insertBefore(node, reference);
                }
                rendered.set(index, {row, node, pinned, target});
                changed = true;
            }
            if (changed) {
                const width = windowRows.offsetWidth;
                if (width > results.clientWidth && width > widest) {
                    widest = width;
                    windowRows.style.minWidth = `max(100%, ${width}px)`;
                }
            }

            const status = failure || (loading ? "正在加载当前行…" : "");
            if (indicatorText.textContent !== status) indicatorText.textContent = status;
            indicator.hidden = !status;
            results.setAttribute("aria-busy", String(loading));
            if (settle && loading) return;
            for (let key = firstSlice; key < afterSlice; key += sliceSize) {
                if (!cache.has(key) && !pending.has(key) && !errors.has(key)) loadSlice(key);
            }
        }

        const observer = new ResizeObserver(() => {
            viewportHeight = results.clientHeight;
            stackSlots = readStackSlots();
            if (pinnedCount) drawStackWindow();
            scrollTo(keepTargetInView ? targetTop() : logicalTop);
        });
        observer.observe(results);
        results.addEventListener("scroll", handleScroll, {passive: true});
        stackList.addEventListener("scroll", drawStackWindow, {passive: true});
        if (headers.length) results.addEventListener("dblclick", handleDoubleClick);
        if (compressed) {
            results.addEventListener("wheel", handleWheel, {passive: false});
            results.addEventListener("keydown", handleKey);
        }
        scrollTo(0);

        function dispose() {
            if (disposed) return;
            disposed = true;
            observer.disconnect();
            results.removeEventListener("scroll", handleScroll);
            results.removeEventListener("wheel", handleWheel);
            results.removeEventListener("keydown", handleKey);
            results.removeEventListener("dblclick", handleDoubleClick);
            stackList.removeEventListener("scroll", drawStackWindow);
            results.style.removeProperty("--log-result-stack-height");
            cancelAnimationFrame(frame);
            clearTimeout(settle);
            for (const controller of pending.values()) controller.abort();
            pending.clear();
        }

        return {dispose, reveal};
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
        const highlight = byId("log-search-highlight");
        const submit = byId("log-search-submit");
        const browse = byId("log-search-browse");
        const cancel = byId("log-search-cancel");
        const presets = byId("log-search-presets");
        const historySelect = byId("log-search-history");
        const clearHistory = byId("log-search-clear-history");
        const results = byId("log-search-results");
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
        let resultView;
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
            const busy = Boolean(activeSearch);
            submit.disabled = !hasFiles || busy || clearingHistory;
            browse.disabled = !hasFiles || busy || clearingHistory;
            cancel.hidden = !activeSearch;
            cancel.disabled = !activeSearch?.id || activeSearch.cancelled;
            historySelect.disabled = !history.length || clearingHistory;
            clearHistory.disabled = !history.length || clearingHistory || Boolean(activeSearch);
            if (!resultView) results.setAttribute("aria-busy", String(busy));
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

        function resetResult(text) {
            resultView?.dispose();
            resultView = undefined;
            results.replaceChildren(element("p", "log-search-empty", text));
            results.scrollTop = 0;
            results.scrollLeft = 0;
        }

        function displayResult(search) {
            if (search.rows) resultView = virtualizeResults(results, search);
            else resetResult(search.raw ? "所选日志没有可显示的内容。" : "没有找到匹配的日志。");
            const summary = search.raw
                ? `共 ${number.format(search.lines)} 行。`
                : `匹配 ${number.format(search.matches)} 次，涉及 ${number.format(search.lines)} 行。`;
            const notices = [summary, search.error, search.historyWarning].filter(Boolean);
            showMessage(notices.join(" "), Boolean(search.error || search.historyWarning));
            renderControls();
        }

        async function startSearch(pattern) {
            if (activeSearch || clearingHistory) return;
            const files = selectedFiles();
            if (!files.upper.length && !files.kernel.length) return;
            const task = {id: null, cancelled: false};
            activeSearch = task;
            showMessage(pattern ? "正在搜索日志…" : "正在读取日志…");
            renderControls();
            try {
                let {search, history_warning: historyWarning} = await request("search-logs", {
                    files, pattern, regex: regex.checked, match_case: matchCase.checked, whole_word: wholeWord.checked,
                    highlight: Boolean(pattern) && highlight.checked,
                });
                task.id = search.id;
                resetResult("日志内容将显示在这里。");
                renderControls();
                if (pattern) refreshHistory();
                let delay = 70;
                while (!search.done && !task.cancelled) {
                    await new Promise(resolve => setTimeout(resolve, delay));
                    delay = 200;
                    if (task.cancelled) return;
                    ({search} = await request(`search-logs/${task.id}`));
                }
                if (task.cancelled) return;
                if (search.error && !search.rows) throw new Error(search.error);
                displayResult({...search, raw: !pattern, historyWarning});
            } catch (error) {
                if (!task.cancelled) showRequestError(error);
            } finally {
                if (!task.cancelled) {
                    activeSearch = null;
                    renderControls();
                }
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

        updateSources(data.log_status);
        refreshHistory();
    }

    window.LogSearch = {
        initialize,
        request,
        virtualizeResults,
        updateStatus(status) {
            updateSources?.(status);
        },
    };
})();

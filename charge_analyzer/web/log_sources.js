(() => {
    "use strict";

    let refreshSources;

    function element(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function sourceRange(source) {
        const range = element("span", "source-file-range");
        if (!Number.isFinite(source?.start) || !Number.isFinite(source?.end)) {
            range.textContent = "无有效时间";
            return range;
        }
        function time(timestamp) {
            const iso = new Date(timestamp).toISOString();
            const label = iso.replace("T", " ").slice(0, timestamp % 1000 ? 23 : 19);
            const node = element("time", "", label);
            node.dateTime = iso;
            return node;
        }
        range.append(time(source.start), " – ", time(source.end));
        return range;
    }

    function initialize(data, mountChargeSource) {
        const {request, virtualizeResults} = window.LogSearch;
        const live = Boolean(data.log_session);
        const compare = document.getElementById("log-compare");
        const sidebar = document.getElementById("log-source-sidebar");
        const content = document.getElementById("log-source-content");
        const groups = new Map();
        let active = null;

        compare.classList.toggle("is-live", live);

        function showMessage(container, text) {
            const message = element("p", "prepared-source-empty", text);
            message.setAttribute("role", "status");
            container.replaceChildren(message);
        }

        function stopIndex(preview) {
            const endpoint = preview.endpoint;
            if (endpoint) {
                preview.endpoint = null;
                request(`${endpoint}/cancel`, {}).catch(() => {});
            }
        }

        function closePreview() {
            const preview = active;
            if (!preview) return;
            active = null;
            preview.entry.button.removeAttribute("aria-current");
            preview.abort?.abort();
            stopIndex(preview);
            preview.viewer?.dispose();
            preview.dispose?.();
            content.replaceChildren();
        }

        function showPreviewError(preview, error) {
            if (active !== preview) return;
            preview.failed = true;
            showMessage(preview.region ?? content, error.message);
        }

        function showLine(preview) {
            const line = preview.targetLine;
            if (line === null || !preview.viewer) return;
            preview.targetLine = null;
            const found = preview.viewer.reveal(line);
            preview.note.hidden = found;
            if (!found) preview.note.textContent = `无法定位第 ${line} 行。源文件可能已变化。`;
            preview.region.focus({preventScroll: true});
        }

        async function monitor(preview, search) {
            try {
                while (active === preview && !search.done) {
                    await new Promise(resolve => setTimeout(resolve, 150));
                    if (active !== preview) return;
                    ({search} = await request(preview.endpoint, undefined, preview.abort.signal));
                }
                if (active !== preview) return;
                if (search.error) throw new Error(search.error);
                if (!search.rows) {
                    showMessage(preview.region, "文件为空。");
                    return;
                }
                preview.viewer = virtualizeResults(preview.region, search, {
                    endpoint: preview.endpoint,
                    sourcePreview: true,
                });
                showLine(preview);
            } catch (error) {
                showPreviewError(preview, error);
            }
        }

        function openPreparedFile(group, preview) {
            const {name} = preview.entry;
            const region = element("div", "log-search-results prepared-source-preview");
            region.tabIndex = 0;
            region.setAttribute("role", "region");
            region.setAttribute("aria-label", `${name} 原始内容`);
            const note = element("p", "prepared-source-note");
            note.hidden = true;
            note.setAttribute("role", "status");
            preview.region = region;
            preview.note = note;
            preview.abort = new AbortController();
            content.replaceChildren(note, region);
            showMessage(region, "正在读取源文件…");

            // Serialize starts for each kind so an old request cannot replace the new index.
            group.starts = group.starts.then(async () => {
                if (active !== preview) return;
                try {
                    const {search} = await request(group.endpoint, {name});
                    preview.endpoint = `${group.endpoint}/${encodeURIComponent(search.id)}`;
                    if (active === preview) void monitor(preview, search);
                    else stopIndex(preview);
                } catch (error) {
                    showPreviewError(preview, error);
                }
            });
        }

        function keepSidebarItemVisible(item) {
            const {top, bottom} = item.getBoundingClientRect();
            const sidebarTop = sidebar.getBoundingClientRect().top + sidebar.clientTop;
            const sidebarBottom = sidebarTop + sidebar.clientHeight;
            if (top < sidebarTop) sidebar.scrollTop += top - sidebarTop;
            else if (bottom > sidebarBottom) sidebar.scrollTop += bottom - sidebarBottom;
        }

        function selectFile(group, entry, line = null) {
            group.details.open = true;
            keepSidebarItemVisible(entry.button);
            if (active?.entry === entry && !active.failed) {
                if (line !== null) {
                    active.targetLine = line;
                    showLine(active);
                }
                return;
            }

            closePreview();
            const preview = {entry, targetLine: line, failed: false};
            active = preview;
            entry.button.setAttribute("aria-current", "true");
            if (group.kind === "charge") {
                try {
                    preview.dispose = mountChargeSource(entry.name, content);
                } catch (error) {
                    showPreviewError(preview, error);
                }
            } else {
                openPreparedFile(group, preview);
            }
        }

        function fileEntry(group, name) {
            const item = element("li");
            const button = element("button", "source-navigation-file");
            button.type = "button";
            button.append(element("span", "source-filename", name));
            if (group.kind === "charge") button.append(sourceRange(data.source_tables?.[name]));
            item.append(button);
            const entry = {item, button, name};
            button.addEventListener("click", () => selectFile(group, entry));
            return entry;
        }

        function refreshGroup(group, filenames, hidden, hint) {
            group.details.hidden = hidden;
            const names = new Set(filenames);
            for (const [name, entry] of group.entries) {
                if (names.has(name)) continue;
                if (active?.entry === entry) {
                    closePreview();
                    showMessage(content, "选择源文件查看原文。");
                }
                group.entries.delete(name);
                entry.item.remove();
            }
            let next = group.message.nextElementSibling;
            for (const name of names) {
                if (!group.entries.has(name)) group.entries.set(name, fileEntry(group, name));
                const {item} = group.entries.get(name);
                if (item !== next) group.list.insertBefore(item, next);
                next = item.nextElementSibling;
            }
            group.message.hidden = names.size > 0;
            group.message.textContent = hint;
        }

        for (const [kind, id, empty] of [
            ["charge", "files", "暂无充电日志。"],
            ["upper", "upper-sources", "暂无已解密的上层日志。"],
            ["kernel", "kernel-sources", "暂无已解压的内核日志。"],
        ]) {
            const details = document.getElementById(id);
            const list = document.getElementById(`${id}-list`);
            const message = element("li", "prepared-source-empty");
            message.setAttribute("role", "status");
            list.append(message);
            groups.set(kind, {kind, details, list, message, empty, endpoint: `log-source/${kind}`,
                entries: new Map(), starts: Promise.resolve()});
        }

        const charge = groups.get("charge");
        const chargeFiles = data.files ?? [];
        refreshGroup(charge, chargeFiles, !chargeFiles.length, charge.empty);

        refreshSources = status => {
            for (const kind of ["upper", "kernel"]) {
                const group = groups.get(kind);
                const ready = live ? (status?.[kind] ?? []).filter(file => file.ready).map(file => file.name) : [];
                refreshGroup(group, ready, !status, live ? group.empty : "请从本地分析页打开源文件。");
            }
        };
        refreshSources(data.log_status);

        if (live) {
            document.addEventListener("log-source-reveal", event => {
                const {kind, name, line} = event.detail ?? {};
                const group = groups.get(kind);
                if (!group || kind === "charge" || !Number.isSafeInteger(line) || line < 1) return;
                const {top, bottom} = compare.getBoundingClientRect();
                if (top < 0 || bottom > document.documentElement.clientHeight) {
                    compare.scrollIntoView({block: "start", inline: "nearest"});
                }

                const entry = group.entries.get(name);
                if (entry) selectFile(group, entry, line);
                else {
                    group.details.open = true;
                    group.message.textContent = "找不到对应的已准备源文件。";
                    group.message.hidden = false;
                    keepSidebarItemVisible(group.message);
                }
            });
        }
    }

    window.LogSources = {
        initialize,
        updateStatus(status) {
            refreshSources?.(status);
        },
    };
})();

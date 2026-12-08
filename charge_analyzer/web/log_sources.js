(() => {
    "use strict";

    let refreshSources;

    function element(tag, className, text) {
        const node = document.createElement(tag);
        node.className = className;
        if (text !== undefined) node.textContent = text;
        return node;
    }

    function initialize(data) {
        const groups = new Map();
        const {request, virtualizeResults} = window.LogSearch;
        const live = Boolean(data.log_session);

        function isActive(group, preview) {
            return group.active === preview && group.details.open && preview.entry.details.open;
        }

        function stopIndex(preview) {
            const endpoint = preview.endpoint;
            if (endpoint) {
                preview.endpoint = null;
                request(`${endpoint}/cancel`, {}).catch(() => {});
            }
        }

        function closePreview(group) {
            const preview = group.active;
            if (!preview) return;
            group.active = null;
            preview.abort.abort();
            stopIndex(preview);
            preview.viewer?.dispose();
            preview.entry.region.replaceChildren();
            preview.entry.note.hidden = true;
        }

        function showPreviewMessage(entry, text) {
            const message = element("p", "prepared-source-empty", text);
            message.setAttribute("role", "status");
            entry.region.replaceChildren(message);
        }

        function failPreview(group, preview, error) {
            if (!isActive(group, preview)) return;
            preview.failed = true;
            showPreviewMessage(preview.entry, error.message);
        }

        function showLine(preview) {
            const {entry, viewer} = preview;
            const line = preview.targetLine;
            if (line === null || !viewer) return;
            preview.targetLine = null;
            const located = viewer.reveal(line);
            entry.note.hidden = located;
            if (!located) entry.note.textContent = `无法定位第 ${line} 行。源文件可能已变化。`;
            entry.region.scrollIntoView({block: "center", inline: "nearest"});
            entry.region.focus({preventScroll: true});
        }

        async function monitor(group, preview, search) {
            try {
                while (isActive(group, preview) && !search.done) {
                    await new Promise(resolve => setTimeout(resolve, 150));
                    if (!isActive(group, preview)) return;
                    ({search} = await request(preview.endpoint, undefined, preview.abort.signal));
                }
                if (!isActive(group, preview)) return;
                if (search.error) throw new Error(search.error);
                if (!search.rows) {
                    showPreviewMessage(preview.entry, "文件为空。");
                    return;
                }
                const region = preview.entry.region;
                region.scrollTop = 0;
                region.scrollLeft = 0;
                preview.viewer = virtualizeResults(region, search, {
                    endpoint: preview.endpoint,
                    sourcePreview: true,
                });
                showLine(preview);
            } catch (error) {
                failPreview(group, preview, error);
            }
        }

        function openPreview(group, entry, line = null) {
            if (!live || !group.details.open || !entry.details.open || !entry.details.isConnected) return;
            const active = group.active;
            if (active?.entry === entry && (!active.failed || line === null)) {
                if (line !== null) {
                    active.targetLine = line;
                    showLine(active);
                }
                return;
            }

            closePreview(group);
            for (const other of group.entries.values()) {
                if (other !== entry && other.details.open) other.details.open = false;
            }
            const preview = {entry, targetLine: line, endpoint: null, viewer: null, failed: false,
                abort: new AbortController()};
            group.active = preview;
            showPreviewMessage(entry, "正在读取源文件…");
            // Finish each start request before starting the next file of this kind.
            group.starts = group.starts.then(async () => {
                if (!isActive(group, preview)) return;
                try {
                    const {search} = await request(group.endpoint, {name: entry.name});
                    preview.endpoint = `${group.endpoint}/${encodeURIComponent(search.id)}`;
                    if (isActive(group, preview)) void monitor(group, preview, search);
                    else stopIndex(preview);
                } catch (error) {
                    failPreview(group, preview, error);
                }
            });
        }

        function fileEntry(group, name) {
            const item = document.createElement("li");
            const details = element("details", "source-file");
            details.setAttribute("name", `prepared-source-${group.kind}`);
            const summary = element("summary", "source-file-name", name);
            const note = element("p", "prepared-source-note");
            note.setAttribute("role", "status");
            note.hidden = true;
            const region = element("div", "log-search-results prepared-source-preview");
            region.tabIndex = 0;
            region.setAttribute("role", "region");
            region.setAttribute("aria-label", `${name} 源文件预览`);
            details.append(summary, note, region);
            item.append(details);
            const entry = {item, name, details, region, note};
            details.addEventListener("toggle", () => {
                if (details.open) openPreview(group, entry);
                else if (group.active?.entry === entry) closePreview(group);
            });
            return entry;
        }

        function refreshGroup(group, status) {
            group.details.hidden = !status;
            const ready = live ? (status?.[group.kind] ?? []).filter(file => file.ready).map(file => file.name) : [];
            const names = new Set(ready);
            for (const [name, entry] of group.entries) {
                if (names.has(name)) continue;
                if (group.active?.entry === entry) closePreview(group);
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
            group.message.textContent = live ? group.empty : "请从本地分析页打开源文件。";
        }

        for (const [kind, empty] of [
            ["upper", "暂无已解密的上层日志。"],
            ["kernel", "暂无已解压的内核日志。"],
        ]) {
            const details = document.getElementById(`${kind}-sources`);
            const list = document.getElementById(`${kind}-sources-list`);
            const message = element("li", "prepared-source-empty");
            message.setAttribute("role", "status");
            list.append(message);
            const group = {kind, details, list, message, empty, endpoint: `log-source/${kind}`,
                entries: new Map(), active: null, starts: Promise.resolve()};
            groups.set(kind, group);
            details.addEventListener("toggle", () => {
                if (!details.open) {
                    closePreview(group);
                    return;
                }
                const opened = [...group.entries.values()].find(entry => entry.details.open);
                if (opened) openPreview(group, opened);
            });
        }

        if (live) {
            document.addEventListener("log-source-reveal", event => {
                const {kind, name, line} = event.detail ?? {};
                const group = groups.get(kind);
                if (!group || !Number.isSafeInteger(line) || line < 1) return;
                group.details.open = true;
                const entry = group.entries.get(name);
                if (!entry) {
                    group.message.textContent = "找不到对应的已准备源文件。";
                    group.message.hidden = false;
                    group.message.scrollIntoView({block: "center"});
                    return;
                }
                entry.details.open = true;
                openPreview(group, entry, line);
                if (!group.active?.viewer) entry.region.scrollIntoView({block: "center", inline: "nearest"});
            });
        }

        refreshSources = status => {
            for (const group of groups.values()) refreshGroup(group, status);
        };
        refreshSources(data.log_status);
    }

    window.LogSources = {
        initialize,
        updateStatus(status) {
            refreshSources?.(status);
        },
    };
})();

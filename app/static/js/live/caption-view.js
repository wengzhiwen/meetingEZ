/**
 * 字幕视图：一轮发言一行，两种语言左右对齐（窄屏上下排列）。
 *
 * 只改变化的文本节点，不重绘整个列表：几小时的会议里，观看设备可能是一台老手机。
 */
const SCROLL_STICK_PX = 96;
const META_GAP_SECONDS = 60;

function formatTime(epochSeconds) {
    return new Date(epochSeconds * 1000).toLocaleTimeString([], {
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit'
    });
}

function setText(node, value) {
    if (node.textContent !== value) node.textContent = value;
}

function buildCell(lane) {
    const cell = document.createElement('div');
    cell.className = 'lv-cell';
    cell.dataset.lane = String(lane);
    const text = document.createElement('span');
    text.className = 'lv-text';
    const tail = document.createElement('span');
    tail.className = 'lv-tail';
    const dots = document.createElement('span');
    dots.className = 'lv-dots';
    dots.setAttribute('aria-hidden', 'true');
    dots.innerHTML = '<i></i><i></i><i></i>';
    cell.append(text, tail, dots);
    return { cell, text, tail, dots };
}

export class CaptionView {
    constructor(scroller, list, { onStickChange = null } = {}) {
        this.scroller = scroller;
        this.list = list;
        this.onStickChange = onStickChange;
        this.rows = new Map();
        this.order = [];
        this.sourceLabels = new Map();
        this.laneCount = 2;
        this.stuck = true;
        this._scrollQueued = false;
        scroller.addEventListener('scroll', () => this._onScroll(), { passive: true });
    }

    setLaneCount(count) {
        this.laneCount = count;
    }

    setSources(sources) {
        this.sourceLabels = new Map(sources.map((source) => [source.id, source.label]));
        this.list.classList.toggle('lv-multi-source', this.sourceLabels.size > 1);
        this.rows.forEach((row) => {
            setText(row.source, this.sourceLabels.get(row.sourceId) || '');
        });
    }

    get size() {
        return this.order.length;
    }

    upsert(segment) {
        if (segment.hidden) {
            this._remove(segment.id);
            return;
        }
        const row = this.rows.get(segment.id) || this._create(segment);
        row.lanes.forEach((lane, index) => this._applyLane(lane, segment, index));
        row.el.classList.toggle('lv-live', !segment.final);
        row.el.classList.toggle('lv-done', Boolean(segment.done));
        this._followBottom();
    }

    _create(segment) {
        const el = document.createElement('article');
        el.className = 'lv-row';
        el.dataset.id = segment.id;

        const meta = document.createElement('div');
        meta.className = 'lv-meta';
        const source = document.createElement('span');
        source.className = 'lv-source';
        const time = document.createElement('time');
        time.textContent = formatTime(segment.t);
        meta.append(source, time);

        const lanes = [];
        const body = document.createElement('div');
        body.className = 'lv-body';
        for (let index = 0; index < segment.lanes.length; index += 1) {
            const lane = buildCell(index);
            lanes.push(lane);
            body.appendChild(lane.cell);
        }
        el.append(meta, body);

        const row = {
            el, meta, source, lanes, seq: segment.seq, t: segment.t, sourceId: segment.source
        };
        setText(source, this.sourceLabels.get(segment.source) || '');
        this.rows.set(segment.id, row);
        this._insert(row);
        return row;
    }

    /** 按 seq 插入：不同音源的发言可能交错到达。 */
    _insert(row) {
        let index = this.order.length;
        while (index > 0 && this.order[index - 1].seq > row.seq) index -= 1;
        const next = this.order[index] || null;
        this.list.insertBefore(row.el, next ? next.el : null);
        this.order.splice(index, 0, row);
        this._refreshMeta(index);
        if (next) this._refreshMeta(index + 1);
    }

    /** 同一音源连续发言时不重复显示来源和时间。 */
    _refreshMeta(index) {
        const row = this.order[index];
        if (!row) return;
        const previous = this.order[index - 1];
        const repeat = previous && previous.sourceId === row.sourceId
            && row.t - previous.t < META_GAP_SECONDS;
        row.meta.classList.toggle('lv-meta-quiet', Boolean(repeat));
    }

    _remove(id) {
        const row = this.rows.get(id);
        if (!row) return;
        const index = this.order.indexOf(row);
        this.order.splice(index, 1);
        row.el.remove();
        this.rows.delete(id);
        this._refreshMeta(index);
    }

    _applyLane(lane, segment, index) {
        const data = segment.lanes[index] || { text: '', tail: '', wait: false, err: false };
        setText(lane.text, data.text || '');
        const tail = data.tail || '';
        setText(lane.tail, tail && data.text ? ` ${tail}` : tail);
        lane.cell.classList.toggle('lv-waiting', Boolean(data.wait));
        lane.cell.classList.toggle('lv-failed', Boolean(data.err) && !data.wait);
        const isOrigin = segment.origin === index;
        lane.cell.classList.toggle('lv-origin', isOrigin);
    }

    _onScroll() {
        const { scrollHeight, scrollTop, clientHeight } = this.scroller;
        const stuck = scrollHeight - scrollTop - clientHeight < SCROLL_STICK_PX;
        if (stuck !== this.stuck) {
            this.stuck = stuck;
            this.onStickChange?.(stuck);
        }
    }

    _followBottom() {
        if (!this.stuck || this._scrollQueued) return;
        this._scrollQueued = true;
        requestAnimationFrame(() => {
            this._scrollQueued = false;
            if (this.stuck) this.scroller.scrollTop = this.scroller.scrollHeight;
        });
    }

    jumpToLatest() {
        this.stuck = true;
        this.onStickChange?.(true);
        this.scroller.scrollTop = this.scroller.scrollHeight;
    }
}

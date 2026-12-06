"""웹차트 갤러리 '당겨서 새로고침' — 아이폰 홈 화면 웹 앱(standalone)용(2026-12-06).

홈 화면에서 연 웹 앱에는 Safari 의 새로고침 손짓이 없어, 차트를 새로 그려도 앱을 닫았다 열어야 했다.
계약:
 ① 웹 앱(standalone)에서만 켠다 — Safari 탭은 자체 손짓이 있으므로 손대지 않는다.
 ② 맨 위(scrollY 0)에서 한 손가락으로 70px 이상 아래로 끌었다 놓으면 location.reload() 한 번.
 ③ 덜 끌었거나, 옆으로 밀었거나, 두 손가락이거나, 내려 읽는 중이면 다시 읽지 않는다.
 ④ 확대 창·확인 창이 떠 있거나 카드를 끄는 중이면 무시한다. 길게 눌러 카드 끌기(dragstart)가 손짓 도중
    시작되면 그 손짓을 버린다 — 놓기(drop → saveOrder) 전에 다시 읽어 옮기던 순서를 잃지 않게.
 ⑤ 리스너는 passive 다(스크롤·고무줄 효과를 막지 않는다).
 ⑥ 다시 읽어도 끌어 놓은 순서는 유지된다 — 새로고침은 저장 순서(localStorage)를 건드리지 않고,
    페이지를 읽을 때 applySavedOrder 가 그 순서로 세운다.

자바스크립트 실행 도구가 저장소에 없으므로, 템플릿에서 이 함수만 잘라 node 에서 가짜 DOM 으로 돌린다.
node 가 없으면(파이 등) 실행 검사는 건너뛴다.
"""
import json
import shutil
import subprocess

import pytest

from modules import web_dashboard as wd

START = "(function installPullToRefresh() {"
END = "\n        })();"


def _source():
    t = wd.HTML_TEMPLATE
    i = t.index(START)
    return t[i:t.index(END, i) + len(END)]


def test_페이지에_안내_자리와_함수가_있다():
    t = wd.HTML_TEMPLATE
    assert '<div id="ptr" aria-hidden="true"></div>' in t.split("<header>")[0]
    assert t.count(START) == 1
    src = _source()
    assert src.count("{ passive: true }") == 2, "touchstart·touchmove 는 passive"
    assert "preventDefault" not in src


HARNESS = r"""
const handlers = {};
let reloads = 0, scrollY = 0, blockedSel = null;
const ptr = { textContent: '', style: { transform: '' }, cls: new Set(),
              classList: { remove(...a) { a.forEach(c => ptr.cls.delete(c)); },
                           toggle(c, on) { on ? ptr.cls.add(c) : ptr.cls.delete(c); } } };
global.window = { navigator: { standalone: CFG.standalone },
                  matchMedia: () => ({ matches: false }), get scrollY() { return scrollY; } };
global.document = {
    getElementById: (id) => id === 'ptr' ? ptr : null,
    querySelector: (sel) => (blockedSel && sel.includes(blockedSel)) ? {} : null,
    addEventListener: (type, fn, opts) => { handlers[type] = { fn, opts }; },
};
global.location = { reload: () => { reloads += 1; } };
SOURCE
const fire = (type, pts) => handlers[type] && handlers[type].fn(
    { touches: pts.map(([x, y]) => ({ clientX: x, clientY: y })) });
const out = { installed: Object.keys(handlers).sort(),
              passive: Object.fromEntries(Object.entries(handlers).map(([k, v]) => [k, !!(v.opts && v.opts.passive)])),
              runs: [] };
for (const g of CFG.gestures) {
    reloads = 0; scrollY = g.scrollY || 0; blockedSel = g.blocked || null;
    fire('touchstart', [g.path[0]].concat(g.second ? [g.second] : []));
    const seen = [];
    for (const [i, p] of g.path.slice(1).entries()) {
        if (g.scrollDuring) scrollY = g.scrollDuring;
        if (g.dragAt === i + 1) { blockedSel = '.card.dragging'; handlers.dragstart.fn({}); }
        if (g.dragEndAt === i + 1) blockedSel = null;              // 놓기(dragend) 뒤 .dragging 이 빠졌다
        fire('touchmove', [p].concat(g.second ? [g.second] : []));
        seen.push({ text: ptr.textContent, ready: ptr.cls.has('ready'), shown: ptr.cls.has('shown') });
    }
    if (g.dragEndBeforeTouchEnd) blockedSel = null;
    fire(g.cancel ? 'touchcancel' : 'touchend', []);
    out.runs.push({ reloads, seen, after: ptr.textContent, shownAfter: ptr.cls.has('shown') });
}
console.log(JSON.stringify(out));
"""

DOWN = [[100, 50], [100, 90], [100, 140]]           # 90px 아래로


def _run_node(standalone, gestures):
    if not shutil.which("node"):
        pytest.skip("node 없음 — 실행 검사는 node 가 있는 기기에서")
    cfg = json.dumps({"standalone": standalone, "gestures": gestures})
    script = HARNESS.replace("CFG", f"({cfg})").replace("SOURCE", _source())
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_브라우저_탭에서는_켜지_않는다():
    out = _run_node(False, [{"path": DOWN}])
    assert out["installed"] == [] and out["runs"][0]["reloads"] == 0


def test_맨_위에서_충분히_끌었다_놓으면_한_번_다시_읽는다():
    out = _run_node(True, [{"path": DOWN}])
    assert out["installed"] == ["dragstart", "touchcancel", "touchend", "touchmove", "touchstart"]
    assert out["passive"]["touchstart"] and out["passive"]["touchmove"]
    run = out["runs"][0]
    assert run["reloads"] == 1
    assert run["seen"][0] == {"text": "↓ 당겨서 새로고침", "ready": False, "shown": True}     # 40px
    assert run["seen"][-1] == {"text": "↻ 놓으면 새로고침", "ready": True, "shown": True}     # 90px
    assert run["after"] == "새로고침 중…"


@pytest.mark.parametrize("gesture,why", [
    ({"path": [[100, 50], [100, 100]]}, "50px — 덜 끌었다"),
    ({"path": [[100, 50], [100, 140], [100, 80]]}, "끝까지 갔다가 30px 로 되돌아와 놓았다"),
    ({"path": [[100, 50], [220, 120], [260, 140]]}, "옆으로 더 많이 밀었다"),
    ({"path": DOWN, "second": [200, 300]}, "두 손가락(확대·축소)"),
    ({"path": DOWN, "scrollY": 400}, "맨 위가 아니다"),
    ({"path": DOWN, "scrollDuring": 30}, "끄는 사이 화면이 내려갔다"),
    ({"path": DOWN, "cancel": True}, "손짓이 취소됐다(touchcancel)"),
    ({"path": DOWN, "blocked": "#lightbox.active"}, "확대 창이 떠 있다"),
    ({"path": DOWN, "blocked": "#confirm.active"}, "삭제 확인 창이 떠 있다"),
    ({"path": DOWN, "blocked": ".card.dragging"}, "카드를 끄는 중"),
    ({"path": DOWN, "dragAt": 1}, "맨 위 카드를 길게 눌러 끌기 시작 후 아래로 끌었다"),
    ({"path": DOWN, "dragAt": 2}, "끄는 도중 카드 끌기가 시작됐다"),
    ({"path": DOWN, "dragAt": 1, "dragEndBeforeTouchEnd": True}, "카드를 놓아 .dragging 이 빠진 뒤 손을 뗐다"),
    ({"path": DOWN + [[100, 160]], "dragAt": 1, "dragEndAt": 3}, "끄는 도중 놓고 손가락은 더 내렸다"),
])
def test_다시_읽지_않는_손짓(gesture, why):
    run = _run_node(True, [gesture])["runs"][0]
    assert run["reloads"] == 0, why
    assert run["shownAfter"] is False, f"{why} — 손을 떼면 안내가 사라진다"


def test_한_번_무시한_뒤에도_다음_손짓은_동작한다():
    out = _run_node(True, [{"path": DOWN, "blocked": "#lightbox.active"}, {"path": DOWN}])
    assert [r["reloads"] for r in out["runs"]] == [0, 1]


ORDER_START = "const ORDER_KEY"
ORDER_END = "function resetOrder()"

ORDER_HARNESS = r"""
const store = new Map(Object.entries(CFG.storage));
global.localStorage = { getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)),
                        removeItem: k => store.delete(k) };
const toolbar = { hidden: true };
const gallery = { cards: CFG.server.map(k => ({ dataset: { key: k } })),
                  querySelectorAll() { return this.cards.slice(); },
                  appendChild(c) { this.cards = this.cards.filter(x => x !== c).concat([c]); } };
global.document = { getElementById: id => id === 'gallery' ? gallery : id === 'order-reset' ? toolbar : null,
                    querySelectorAll: () => gallery.cards.slice() };
SOURCE
applySavedOrder();
console.log(JSON.stringify({ order: gallery.cards.map(c => c.dataset.key), resetShown: !toolbar.hidden,
                             storage: Object.fromEntries(store) }));
"""


def test_새로고침은_저장_순서를_건드리지_않는다():
    src = _source()
    assert "localStorage" not in src and "ORDER_KEY" not in src and "resetOrder" not in src


def test_쓸어서_다시_읽으면_끌어_놓은_순서로_다시_선다():
    if not shutil.which("node"):
        pytest.skip("node 없음 — 실행 검사는 node 가 있는 기기에서")
    assert _run_node(True, [{"path": DOWN}])["runs"][0]["reloads"] == 1
    t = wd.HTML_TEMPLATE
    i = t.index(ORDER_START)
    saved = json.dumps(["C", "A", "B"])
    cfg = json.dumps({"storage": {"chartOrder.v1": saved}, "server": ["NEW", "A", "B", "C"]})  # 서버는 최신순
    script = ORDER_HARNESS.replace("CFG", f"({cfg})").replace("SOURCE", t[i:t.index(ORDER_END, i)])
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["order"] == ["NEW", "C", "A", "B"], "끌어 놓은 순서 유지, 새로 그린 차트만 맨 앞"
    assert out["resetShown"] is True
    assert out["storage"] == {"chartOrder.v1": saved}, "읽기만 하고 저장 순서는 그대로"

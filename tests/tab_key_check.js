// 代码框 Tab 键行为回归（Node，无浏览器依赖）
// 背景：练习框与教程实操框原先没有 keydown 处理，Tab 直接触发浏览器默认行为
//       ——把焦点跳到下一个元素，用户想缩进却"跳出输入框"。
//       力扣编辑器虽然有处理，但只支持插入，Shift+Tab 仍会跳出。
// 本测试守护：Tab 插入缩进且阻止默认跳转、Shift+Tab 反缩进、多行整体缩进。
const fs = require('fs');
const path = require('path');

// ---- 最小 DOM mock：够 attachTabKey / insertIndent 用 ----
function makeTextarea(value, selStart, selEnd) {
  const listeners = {};
  return {
    value: value,
    selectionStart: selStart === undefined ? value.length : selStart,
    selectionEnd: selEnd === undefined ? value.length : selEnd,
    dataset: {},
    style: {},
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    dispatchEvent(evt) {
      const fns = listeners[evt.type] || [];
      let notCancelled = true;
      for (const fn of fns) {
        const e = Object.assign({}, evt, {
          preventDefault() { notCancelled = false; },
          stopPropagation() {},
          target: this,
        });
        fn.call(this, e);
      }
      return notCancelled;
    }
  };
}

global.document = {
  createElement() { return { style: {}, children: [], appendChild() {}, setAttribute() {} }; },
  getElementById() { return null; },
  querySelectorAll() { return []; },
};

eval(fs.readFileSync(path.join(__dirname, '..', 'webapp', 'static', 'labs.js'), 'utf8'));

function pressTab(ta, shift) {
  return ta.dispatchEvent({ type: 'keydown', key: 'Tab', shiftKey: !!shift });
}

let pass = 0, fail = 0;
function check(name, cond, detail) {
  if (cond) { pass++; console.log(`  PASS  ${name}`); }
  else { fail++; console.log(`  FAIL  ${name}  ${detail === undefined ? '' : JSON.stringify(detail)}`); }
}

// ---- 1. 单行：Tab 插入 4 空格，且阻止默认跳焦点 ----
{
  const ta = makeTextarea('def f():');
  attachTabKey(ta);
  const notCancelled = pressTab(ta, false);
  check('Tab 插入 4 空格', ta.value === 'def f():    ', ta.value);
  check('Tab 阻止默认跳转', notCancelled === false, notCancelled);
  check('光标落在缩进后', ta.selectionStart === 12, ta.selectionStart);
}

// ---- 2. 光标在行中：在光标处插入，不是行尾 ----
{
  const ta = makeTextarea('abc', 1, 1);
  attachTabKey(ta);
  pressTab(ta, false);
  check('光标处插入', ta.value === 'a    bc', ta.value);
}

// ---- 3. Shift+Tab 反缩进 ----
{
  const ta = makeTextarea('    pass', 8, 8);
  attachTabKey(ta);
  const notCancelled = pressTab(ta, true);
  check('Shift+Tab 去掉 4 空格', ta.value === 'pass', ta.value);
  check('Shift+Tab 也阻止默认', notCancelled === false, notCancelled);
}

// ---- 4. Shift+Tab 对不足一档的缩进：去掉行首空格，不报错 ----
{
  const ta = makeTextarea('  x', 3, 3);
  attachTabKey(ta);
  pressTab(ta, true);
  check('不足一档也能反缩进', ta.value === 'x', ta.value);
}

// ---- 5. 多行选中：每行都加缩进 ----
{
  const ta = makeTextarea('a\nb\nc', 0, 5);
  attachTabKey(ta);
  pressTab(ta, false);
  check('多行整体缩进', ta.value === '    a\n    b\n    c', ta.value);
}

// ---- 6. 多行选中后 Shift+Tab：每行都去缩进 ----
{
  const ta = makeTextarea('    a\n    b', 0, 11);
  attachTabKey(ta);
  pressTab(ta, true);
  check('多行整体反缩进', ta.value === 'a\nb', ta.value);
}

// ---- 7. 幂等绑定：重复 attach 不会叠加监听 ----
{
  const ta = makeTextarea('x', 1, 1);
  attachTabKey(ta);
  attachTabKey(ta);
  attachTabKey(ta);
  pressTab(ta, false);
  check('重复绑定不叠加', ta.value === 'x    ', ta.value);
}

// ---- 8. 非 Tab 键不受影响 ----
{
  const ta = makeTextarea('x', 1, 1);
  attachTabKey(ta);
  const notCancelled = ta.dispatchEvent({ type: 'keydown', key: 'a' });
  check('普通按键不拦截', notCancelled === true);
  check('普通按键不改内容', ta.value === 'x');
}

// ---- 9. 值变化时派发 input，保证自动保存仍会触发 ----
{
  const ta = makeTextarea('x', 1, 1);
  let inputFired = 0;
  ta.addEventListener('input', () => { inputFired++; });
  attachTabKey(ta);
  pressTab(ta, false);
  check('Tab 后触发 input（自动保存能感知）', inputFired === 1, inputFired);
}

// ---- 10. 源码层面：两处 textarea 都必须调用 attachTabKey ----
{
  const src = fs.readFileSync(path.join(__dirname, '..', 'webapp', 'static', 'labs.js'), 'utf8');
  const calls = (src.match(/attachTabKey\(/g) || []).length;
  // 1 次是函数定义，其余是调用点
  check('labs.js 有两处调用 attachTabKey', calls >= 3, calls);
  const html = fs.readFileSync(
    path.join(__dirname, '..', 'webapp', 'templates', 'index.html'), 'utf8');
  check('力扣编辑器用统一 Tab 处理', html.includes('attachTabKey'), '未接入');
}

console.log(`\n${pass} passed, ${fail} failed`);
console.log(fail === 0 ? 'TAB_CHECK_OK' : 'TAB_CHECK_FAILED');
process.exit(fail === 0 ? 0 : 1);

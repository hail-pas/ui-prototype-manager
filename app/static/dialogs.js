(() => {
  let confirmDialogResolve = null;
  let messageDialogResolve = null;

  function ensureMessageDialog() {
    let dialog = document.getElementById('messageDialog');
    if (dialog) return dialog;
    dialog = document.createElement('dialog');
    dialog.id = 'messageDialog';
    dialog.className = 'dialog compact-dialog';
    dialog.innerHTML = `
      <form method="dialog">
        <h2>提示</h2>
        <p class="message-dialog-text"></p>
        <div class="dialog-actions">
          <button type="button" class="primary-btn message-dialog-ok">确定</button>
        </div>
      </form>`;
    document.body.appendChild(dialog);
    return dialog;
  }

  function showMessage(message, {title = '提示', buttonText = '确定'} = {}) {
    const dialog = ensureMessageDialog();
    const titleNode = dialog.querySelector('h2');
    const textNode = dialog.querySelector('.message-dialog-text');
    const ok = dialog.querySelector('.message-dialog-ok');

    if (messageDialogResolve) {
      const resolve = messageDialogResolve;
      messageDialogResolve = null;
      resolve();
    }
    if (dialog.open) dialog.close();
    titleNode.textContent = title;
    textNode.textContent = String(message || '');
    ok.textContent = buttonText;

    return new Promise((resolve) => {
      messageDialogResolve = resolve;
      const settle = () => {
        if (!messageDialogResolve) return;
        const currentResolve = messageDialogResolve;
        messageDialogResolve = null;
        ok.onclick = null;
        dialog.oncancel = null;
        dialog.onclose = null;
        if (dialog.open) dialog.close();
        currentResolve();
      };
      ok.onclick = settle;
      dialog.oncancel = (event) => {
        event.preventDefault();
        settle();
      };
      dialog.onclose = () => {
        if (!messageDialogResolve) return;
        const currentResolve = messageDialogResolve;
        messageDialogResolve = null;
        ok.onclick = null;
        dialog.oncancel = null;
        dialog.onclose = null;
        currentResolve();
      };
      dialog.showModal();
      requestAnimationFrame(() => ok.focus());
    });
  }

  function ensureConfirmDialog() {
    let dialog = document.getElementById('confirmDialog');
    if (dialog) return dialog;
    dialog = document.createElement('dialog');
    dialog.id = 'confirmDialog';
    dialog.className = 'dialog compact-dialog';
    dialog.innerHTML = `
      <form method="dialog">
        <h2>确认操作</h2>
        <p id="confirmText"></p>
        <div class="dialog-actions">
          <button type="button" id="confirmCancel" class="ghost-btn">取消</button>
          <button type="button" id="confirmOk" class="primary-btn">确定</button>
        </div>
      </form>`;
    document.body.appendChild(dialog);
    return dialog;
  }

  function showConfirm(message, {
    title = '确认操作',
    confirmText = '确定',
    cancelText = '取消',
    danger = false,
  } = {}) {
    const confirmDialog = ensureConfirmDialog();
    const titleNode = confirmDialog.querySelector('h2');
    const textNode = document.getElementById('confirmText');
    const ok = document.getElementById('confirmOk');
    const cancel = document.getElementById('confirmCancel');

    if (confirmDialogResolve) {
      const resolve = confirmDialogResolve;
      confirmDialogResolve = null;
      resolve(false);
    }
    if (confirmDialog.open) confirmDialog.close();
    titleNode.textContent = title;
    textNode.textContent = String(message || '');
    ok.textContent = confirmText;
    cancel.textContent = cancelText;
    ok.className = danger ? 'danger-btn' : 'primary-btn';

    return new Promise((resolve) => {
      confirmDialogResolve = resolve;
      const settle = (result) => {
        if (!confirmDialogResolve) return;
        const currentResolve = confirmDialogResolve;
        confirmDialogResolve = null;
        ok.onclick = null;
        cancel.onclick = null;
        confirmDialog.oncancel = null;
        confirmDialog.onclose = null;
        if (confirmDialog.open) confirmDialog.close();
        currentResolve(result);
      };
      ok.onclick = () => settle(true);
      cancel.onclick = () => settle(false);
      confirmDialog.oncancel = (event) => {
        event.preventDefault();
        settle(false);
      };
      confirmDialog.onclose = () => {
        if (!confirmDialogResolve) return;
        const currentResolve = confirmDialogResolve;
        confirmDialogResolve = null;
        ok.onclick = null;
        cancel.onclick = null;
        confirmDialog.oncancel = null;
        confirmDialog.onclose = null;
        currentResolve(false);
      };
      confirmDialog.showModal();
      requestAnimationFrame(() => cancel.focus());
    });
  }

  window.UIPMDialog = Object.freeze({alert: showMessage, confirm: showConfirm});
})();

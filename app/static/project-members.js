(() => {
  const dialog = document.getElementById('projectMembersDialog');
  const ownerDialog = document.getElementById('projectOwnerDialog');
  const list = document.getElementById('projectMembersList');
  const selection = document.getElementById('selectedMembers');
  const selectionCount = document.getElementById('selectedMembersCount');
  const selectedList = selection.querySelector('ul');
  const ownerSelection = document.getElementById('selectedOwner');
  const membersStatus = document.getElementById('projectMembersStatus');
  const ownerStatus = document.getElementById('projectOwnerStatus');
  const close = document.getElementById('closeMembersBtn');
  const closeOwner = document.getElementById('closeOwnerBtn');
  const save = document.getElementById('saveMembersBtn');
  const transfer = document.getElementById('transferProjectBtn');
  const project = '/api/projects/' + encodeURIComponent(document.getElementById('app').dataset.projectId);
  const membersUrl = project + '/members';
  const roles = {owner: '拥有者', read: '只读', write: '读写'};
  const selectedMembers = new Map();
  let members = [];
  let selectedOwner = null;
  let working = false;

  function sendJson(url, method, data, signal) {
    return api(url, {
      method,
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(data),
      signal
    });
  }

  function setStatus(status, message = '', error = false) {
    status.textContent = message;
    status.classList.toggle('is-error', error);
  }

  function button(label, handler) {
    const element = document.createElement('button');
    element.type = 'button';
    element.className = 'ghost-btn';
    element.textContent = label;
    element.addEventListener('click', handler);
    return element;
  }

  function userLabel(profile) {
    const name = profile?.nickname || profile?.username || '账号资料不可用';
    const identity = document.createElement('span');
    identity.className = 'member-identity';
    const avatar = document.createElement('span');
    avatar.className = 'member-avatar';
    avatar.setAttribute('aria-hidden', 'true');
    avatar.textContent = Array.from(name)[0].toUpperCase();
    if (profile?.avatar_url) {
      const image = document.createElement('img');
      image.alt = '';
      image.referrerPolicy = 'no-referrer';
      image.addEventListener('error', () => image.remove(), {once: true});
      image.src = profile.avatar_url;
      avatar.append(image);
    }
    const text = document.createElement('span');
    text.className = 'member-identity-text';
    const title = document.createElement('strong');
    title.textContent = name;
    text.append(title);
    if (profile?.nickname && profile.nickname !== profile.username) {
      const username = document.createElement('span');
      username.textContent = '@' + profile.username;
      text.append(username);
    }
    identity.append(avatar, text);
    return identity;
  }

  function createUserPicker(modal, status, onSelect) {
    const form = modal.querySelector('.project-user-picker form');
    const input = form.querySelector('input');
    const find = form.querySelector('button');
    const options = modal.querySelector('.member-options');
    let lookup = null;

    function clearLookup() {
      lookup?.abort();
      lookup = null;
      options.hidden = true;
      options.replaceChildren();
      find.disabled = false;
      find.setAttribute('aria-expanded', 'false');
    }

    function reset() {
      clearLookup();
      form.reset();
    }

    input.addEventListener('input', () => {
      clearLookup();
      if (!working) setStatus(status);
    });
    modal.addEventListener('close', reset);
    modal.addEventListener('cancel', event => {
      if (working || !options.hidden) {
        event.preventDefault();
        if (!options.hidden) {
          clearLookup();
          input.focus();
          setStatus(status);
        }
      }
    });

    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (working || lookup) return;
      clearLookup();
      const username = input.value.trim();
      if (!/^[A-Za-z0-9_-]{3,64}$/.test(username)) {
        setStatus(status, '请输入完整的 Pero 用户名', true);
        return;
      }

      const controller = new AbortController();
      lookup = controller;
      find.disabled = true;
      setStatus(status, '正在查找用户…');
      try {
        const result = await sendJson(membersUrl + '/lookup', 'POST', {username}, controller.signal);
        if (lookup !== controller) return;
        if (!result) {
          setStatus(status, '未找到可选用户，请核对完整用户名');
          return;
        }

        const option = button('', () => {
          if (working) return;
          reset();
          setStatus(status);
          onSelect(result);
        });
        option.className = 'member-option';
        option.append(userLabel(result.profile));
        options.replaceChildren(option);
        options.hidden = false;
        find.setAttribute('aria-expanded', 'true');
        option.focus();
        setStatus(status, '请从下拉结果中选择用户');
      } catch (error) {
        if (lookup === controller) setStatus(status, error.message, true);
      } finally {
        if (lookup === controller) {
          lookup = null;
          find.disabled = false;
        }
      }
    });

    return {reset, focus: () => input.focus()};
  }

  function updateControls() {
    close.disabled = working;
    closeOwner.disabled = working;
    save.disabled = working || !selectedMembers.size;
    transfer.disabled = working || !selectedOwner;
    for (const control of selectedList.querySelectorAll('select, button')) control.disabled = working;
  }

  function renderSelection() {
    selection.hidden = !selectedMembers.size;
    selectionCount.textContent = '已选 ' + selectedMembers.size + ' 人';
    selectedList.replaceChildren();
    for (const member of selectedMembers.values()) {
      const row = document.createElement('li');
      const picker = document.createElement('span');
      picker.className = 'member-permission-picker';
      const permission = document.createElement('select');
      permission.setAttribute('aria-label', (member.profile?.username || '该用户') + '的权限');
      for (const value of ['read', 'write']) permission.add(new Option(roles[value], value));
      permission.value = member.permission;
      permission.addEventListener('change', () => { member.permission = permission.value; });
      picker.append(permission);
      const remove = button('取消选择', () => {
        if (working) return;
        selectedMembers.delete(member.user_id);
        renderSelection();
        memberPicker.focus();
      });
      row.append(userLabel(member.profile), picker, remove);
      selectedList.append(row);
    }
    updateControls();
  }

  function addMember(member, username) {
    if (working) return;
    if (selectedMembers.has(member.user_id)) {
      setStatus(membersStatus, '该用户已选中');
      return;
    }
    const permission = members.find(item => item.user_id === member.user_id)?.permission || 'read';
    selectedMembers.set(member.user_id, {user_id: member.user_id, profile: member.profile, username, permission});
    setStatus(membersStatus);
    renderSelection();
  }

  function selectOwner(member) {
    selectedOwner = member;
    ownerSelection.replaceChildren();
    ownerSelection.hidden = !member;
    if (member) ownerSelection.append(userLabel(member.profile));
    updateControls();
  }

  const memberPicker = createUserPicker(dialog, membersStatus, member => {
    addMember(member, member.profile.username);
    memberPicker.focus();
  });
  const ownerPicker = createUserPicker(ownerDialog, ownerStatus, member => {
    selectOwner(member);
    transfer.focus();
  });

  function openOwnerDialog() {
    if (working) return;
    ownerPicker.reset();
    selectOwner(null);
    setStatus(ownerStatus);
    ownerDialog.showModal();
  }

  async function load() {
    members = await api(membersUrl);
    list.replaceChildren();
    for (const member of members) {
      const row = document.createElement('li');
      const role = document.createElement('span');
      role.className = 'member-role';
      role.textContent = roles[member.permission];
      const actions = document.createElement('span');
      actions.className = 'member-row-actions';
      if (member.permission === 'owner') {
        const open = button('转移拥有权', openOwnerDialog);
        open.classList.add('transfer-owner-btn');
        actions.append(open);
      } else {
        const select = button('选择', () => addMember(member));
        const remove = button('移除', () => mutate(membersStatus, async () => {
          if (!await window.UIPMDialog.confirm('确认移除该用户的项目权限？', {
            title: '移除项目成员', confirmText: '移除', danger: true
          })) return;
          await api(membersUrl + '/' + encodeURIComponent(member.user_id), {method: 'DELETE'});
          selectedMembers.delete(member.user_id);
          renderSelection();
          await load();
          setStatus(membersStatus, '已移除项目成员');
        }));
        actions.append(select, remove);
      }
      row.append(userLabel(member.profile), role, actions);
      list.append(row);
    }
  }

  async function mutate(status, operation) {
    if (working) return;
    working = true;
    updateControls();
    setStatus(status);
    try {
      await operation();
    } catch (error) {
      setStatus(status, error.message, true);
    } finally {
      working = false;
      updateControls();
    }
  }

  document.getElementById('projectMembersBtn').addEventListener('click', async () => {
    selectedMembers.clear();
    renderSelection();
    memberPicker.reset();
    members = [];
    list.replaceChildren();
    const loadingMessage = '正在加载项目成员…';
    setStatus(membersStatus, loadingMessage);
    dialog.showModal();
    try {
      await load();
      if (membersStatus.textContent === loadingMessage) setStatus(membersStatus);
    } catch (error) {
      setStatus(membersStatus, error.message, true);
    }
  });

  close.addEventListener('click', () => dialog.close());
  closeOwner.addEventListener('click', () => ownerDialog.close());

  save.addEventListener('click', () => mutate(membersStatus, async () => {
    const users = Array.from(selectedMembers.values(), ({user_id, username, permission}) => ({user_id, username, permission}));
    const {updated} = await sendJson(membersUrl, 'PUT', {users});
    selectedMembers.clear();
    renderSelection();
    memberPicker.reset();
    await load();
    setStatus(membersStatus, '已保存 ' + updated + ' 人的项目权限');
  }));

  transfer.addEventListener('click', () => mutate(ownerStatus, async () => {
    const {user_id, profile} = selectedOwner;
    const username = profile.username;
    const name = profile.nickname && profile.nickname !== username ? profile.nickname + '（@' + username + '）' : username;
    if (!await window.UIPMDialog.confirm('将项目拥有权转移给 ' + name + '？新拥有者可管理成员及删除项目。', {
      title: '确认转移拥有权', confirmText: '确认转移', danger: true
    })) return;
    await sendJson(project + '/owner', 'PUT', {user_id, username});
    ownerDialog.close();
    dialog.close();
    await window.UIPMDialog.alert('项目拥有权已转移');
    location.reload();
  }));
})();

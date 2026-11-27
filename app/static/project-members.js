(() => {
  const dialog = document.getElementById('projectMembersDialog');
  const form = document.getElementById('projectMembersForm');
  const list = document.getElementById('projectMembersList');
  const input = document.getElementById('memberUserId');
  const permission = document.getElementById('memberPermission');
  const error = document.getElementById('projectMembersError');
  const base = '/api/projects/' + encodeURIComponent(document.getElementById('app').dataset.projectId) + '/members';
  async function request(url, options) {
    const response = await fetch(url, options);
    if (response.status === 401) {
      location.href = '/login?next=' + encodeURIComponent(location.pathname);
      throw new Error('登录已过期');
    }
    if (!response.ok) throw new Error((await response.json()).detail || '操作失败');
    return response.json();
  }
  async function load() {
    const members = await request(base);
    list.replaceChildren();
    for (const member of members) {
      const row = document.createElement('div');
      const label = document.createElement('span');
      label.textContent = member.user_id + ' · ' + ({owner:'拥有者',read:'只读',write:'读写'})[member.permission];
      row.append(label);
      if (member.permission !== 'owner') {
        const edit = document.createElement('button');
        edit.type = 'button'; edit.className = 'ghost-btn'; edit.textContent = '修改';
        edit.onclick = () => { input.value = member.user_id; permission.value = member.permission; input.focus(); };
        const remove = document.createElement('button');
        remove.type = 'button'; remove.className = 'ghost-btn'; remove.textContent = '移除';
        remove.onclick = async () => {
          if (!confirm('确认移除该用户的项目权限？')) return;
          try { await request(base + '/' + encodeURIComponent(member.user_id), {method:'DELETE'}); await load(); }
          catch (e) { error.textContent = e.message; }
        };
        row.append(edit, remove);
      }
      list.append(row);
    }
  }
  document.getElementById('projectMembersBtn').onclick = async () => {
    error.textContent = ''; form.reset(); list.replaceChildren(); dialog.showModal();
    try { await load(); } catch (e) { error.textContent = e.message; }
  };
  document.getElementById('closeMembersBtn').onclick = () => dialog.close();
  form.addEventListener('submit', async event => {
    event.preventDefault(); error.textContent = '';
    const submit = form.querySelector('[type=submit]');
    submit.disabled = true;
    try {
      await request(base + '/' + encodeURIComponent(input.value.trim()), {
        method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify({permission:permission.value})
      });
      form.reset(); await load();
    } catch (e) { error.textContent = e.message; }
    finally { submit.disabled = false; }
  });
})();

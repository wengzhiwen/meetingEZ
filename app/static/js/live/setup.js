/** 创建会议房间。 */
const form = document.getElementById('setupForm');
const errorBox = document.getElementById('setupError');
const button = document.getElementById('setupSubmit');
const first = document.getElementById('languageA');
const second = document.getElementById('languageB');

function validateLanguages() {
    const same = first.value === second.value;
    second.setCustomValidity(same ? '两种语言不能相同' : '');
}

first.addEventListener('change', validateLanguages);
second.addEventListener('change', validateLanguages);
validateLanguages();

form.addEventListener('submit', async (event) => {
    event.preventDefault();
    button.disabled = true;
    errorBox.hidden = true;
    const data = new FormData(form);
    try {
        const response = await fetch('/api/live/rooms', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                title: data.get('title'),
                languages: [data.get('languageA'), data.get('languageB')].filter(Boolean),
                projectId: data.get('project'),
                meetingDir: data.get('meetingDir'),
                terms: data.get('terms')
            })
        });
        const body = await response.json();
        if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
        location.href = `/live/${body.id}?k=${encodeURIComponent(body.key)}`;
    } catch (error) {
        errorBox.textContent = `创建会议失败：${error.message}`;
        errorBox.hidden = false;
        button.disabled = false;
    }
});

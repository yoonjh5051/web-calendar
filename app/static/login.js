const form = document.getElementById("form");
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = document.getElementById("btn"), err = document.getElementById("err");
  btn.disabled = true; err.textContent = "";
  try {
    const res = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({
        username: document.getElementById("username").value,
        password: document.getElementById("password").value,
      }),
    });
    if (res.ok) { location.href = "/"; return; }
    const data = await res.json().catch(() => ({}));
    err.textContent = data.detail || "로그인에 실패했습니다.";
    form.classList.remove("shake"); void form.offsetWidth; form.classList.add("shake");
    document.getElementById("password").select();
  } catch {
    err.textContent = "서버에 연결할 수 없습니다.";
  } finally {
    btn.disabled = false;
  }
});

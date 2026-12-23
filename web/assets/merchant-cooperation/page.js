(() => {
  const common = ["营业执照及相关经营资质", "商家名称、LOGO及简介", "联系人姓名及账号绑定手机号"];
  const extra = {
    brand: ["品牌介绍及品牌授权证明（如适用）", "商品图片、商品介绍及购买链接"],
    store: ["门店地址、营业时间及联系方式", "门店实景照片及服务介绍"],
  };
  function select(type) {
    for (const tab of document.querySelectorAll(".tabs button"))
      tab.setAttribute("aria-selected", String(tab.dataset.type === type));
    const panel = document.querySelector("#materials");
    panel.setAttribute("aria-labelledby", "tab-" + type);
    panel.replaceChildren(
      ...[...common, ...extra[type]].map((t) => {
        const e = document.createElement("li");
        e.textContent = t;
        return e;
      }),
    );
  }
  document.querySelectorAll(".tabs button").forEach((t) => {
    t.addEventListener("click", () => select(t.dataset.type));
    t.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        const other = document.querySelector('.tabs button:not([aria-selected="true"])');
        select(other.dataset.type);
        other.focus();
      }
    });
  });
  const merchantType = document.getElementById("merchant-type");
  function chooseMerchant(type) {
    select(type);
    merchantType.value = type;
    document.querySelector("#cta-copy").textContent =
      type === "brand"
        ? "欢迎品牌方与渠道商加入，沟通商品展示、产品试用及联合推广。"
        : "欢迎线下宠物门店加入，沟通门店展示、文创到店及联合活动。";
  }
  merchantType.addEventListener("change", () => chooseMerchant(merchantType.value));
  document.querySelectorAll(".select-merchant").forEach((link) => {
    link.addEventListener("click", () => chooseMerchant(link.dataset.type));
  });
  select("brand");
})();
(() => {
  const form = document.getElementById("lead-form");
  const status = document.getElementById("lead-status");
  const submit = form.querySelector('[type="submit"]');
  let busy = false;
  function show(message, state) {
    status.textContent = message;
    status.dataset.state = state;
  }
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy || !form.reportValidity()) return;
    if (location.protocol === "file:") {
      show("当前为本地预览，信息尚未提交。请在已部署的合作页面提交。", "error");
      return;
    }
    const data = Object.fromEntries(new FormData(form));
    const type = document.getElementById("merchant-type");
    // Send structured merchant_type while keeping the message prefix for compatibility.
    data.merchant_type = type.value;
    data.message = "【" + type.selectedOptions[0].textContent + "】" + data.message;
    data.consent = form.elements.consent.checked;
    busy = true;
    submit.disabled = true;
    submit.textContent = "正在提交…";
    show("正在保存合作信息…", "pending");
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(form.action, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
        signal: controller.signal,
      });
      const result = await response.json().catch(() => null);
      if (!response.ok || !result || result.ok !== true || !result.id) {
        throw new Error((result && result.message) || "暂时无法提交，请稍后重试。");
      }
      form.reset();
      document.getElementById("cta-copy").textContent = "欢迎宠物品牌、渠道商和线下门店与我们沟通合作。";
      show("合作意向已收到，感谢你的关注！我们会通过预留手机号与你联系。", "success");
    } catch (error) {
      show(
        error.name === "AbortError"
          ? "提交超时，尚未确认保存。请重试，相同信息不会重复登记。"
          : error.message || "网络异常，请稍后重试。",
        "error",
      );
    } finally {
      clearTimeout(timeout);
      busy = false;
      submit.disabled = false;
      submit.textContent = "提交合作意向 ↗";
    }
  });
})();

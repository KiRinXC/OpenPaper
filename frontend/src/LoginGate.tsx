import { Eye, EyeOff } from "lucide-react";
import { useState } from "react";

type LoginGateProps = {
  pending?: boolean;
};

function loginErrorMessage() {
  const code = new URLSearchParams(window.location.search).get("login_error");
  if (code === "locked") return "尝试次数过多，请稍后再试";
  if (code === "credentials") return "用户名或密码不正确";
  if (code) return "登录失败，请再试一次";
  return "";
}

export default function LoginGate({ pending = false }: LoginGateProps) {
  const error = loginErrorMessage();
  const [passwordVisible, setPasswordVisible] = useState(false);

  return (
    <div className="login-screen">
      <header className="site-header">
        <div className="header-inner">
          <a className="brand" href="/" aria-label="OpenPaper 首页">
            <span className="brand-mark" aria-hidden="true">
              <img src="/favicon.svg" alt="" />
            </span>
            <span>
              <strong>OpenPaper</strong>
              <small>个人研究论文库</small>
            </span>
          </a>
        </div>
      </header>
      <main className="login-main">
        <section className="login-card" aria-labelledby="login-title">
          <div className="login-copy">
            <p className="eyebrow">Library access</p>
            <h1 id="login-title">登录论文库</h1>
            <p>
              这是你的个人研究论文库。登录之后才能检索顶会论文、查看收藏和调整更新设置。
            </p>
            <ul>
              <li>论文、收藏和设置都留在这台服务器上</li>
              <li>换一台电脑，用同一组账号密码即可继续看</li>
              <li>未登录时不能进入原来的首页</li>
            </ul>
          </div>
          <form
            className="login-form"
            method="post"
            action="/api/auth/login"
            autoComplete="on"
          >
            <label className="login-field" htmlFor="username">
              <span>用户名</span>
              <input
                id="username"
                name="username"
                type="text"
                autoComplete="username"
                autoCapitalize="none"
                autoCorrect="off"
                spellCheck={false}
                required
              />
            </label>
            <label className="login-field" htmlFor="password">
              <span>密码</span>
              <span className="login-password">
                <input
                  id="password"
                  name="password"
                  type={passwordVisible ? "text" : "password"}
                  autoComplete="current-password"
                  required
                />
                <button
                  className="login-password-toggle"
                  type="button"
                  aria-label={passwordVisible ? "隐藏密码" : "显示密码"}
                  aria-pressed={passwordVisible}
                  onClick={() => setPasswordVisible((visible) => !visible)}
                >
                  {passwordVisible ? (
                    <EyeOff size={18} aria-hidden="true" />
                  ) : (
                    <Eye size={18} aria-hidden="true" />
                  )}
                </button>
              </span>
            </label>
            <p className="login-status" role="status">
              {pending ? "正在确认登录状态" : ""}
            </p>
            <p className="login-error" role="alert">
              {error}
            </p>
            <button className="primary-button" type="submit">
              进入论文库
            </button>
          </form>
        </section>
      </main>
    </div>
  );
}

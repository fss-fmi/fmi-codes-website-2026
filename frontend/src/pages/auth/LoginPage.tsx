import { useState } from 'react';
import { Link, useNavigate, useLocation } from 'react-router-dom';
import Navbar from '@/components/layout/Navbar';
import Panel from '@/components/common/Panel';
import Field from '@/components/common/Field';
import Input from '@/components/common/Input';
import Select from '@/components/common/Select';
import Button from '@/components/common/Button';
import FormAlert from '@/components/common/FormAlert';
import RetryNotice from '@/components/common/RetryNotice';
import { useAuth } from '@/context/AuthContext';
import { useIsMobile } from '@/hooks/useIsMobile';
import { RETRYING_LABEL, retryingText, useRateLimitRetry } from '@/hooks/useRateLimitRetry';
import api from '@/lib/api';
import { errorMessage, isAbortError } from '@/lib/errors';
import type { User } from '@/types/auth';

type Role = 'participant' | 'mentor' | 'admin';

const ROLES: Role[] = ['participant', 'mentor', 'admin'];

const ROLE_DEFAULT: Record<Role, string> = {
  participant: '/team',
  mentor: '/mentorDashboard',
  admin: '/admin/matching',
};

const ROLE_LABEL: Record<Role, string> = {
  participant: 'PARTICIPANT',
  mentor: 'MENTOR',
  admin: 'ADMIN',
};

export default function LoginPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const { login } = useAuth();
  const isMobile = useIsMobile();
  const { run: withRetry, cancel: cancelRetry, retrying, waitSeconds } = useRateLimitRetry();

  const [role, setRole] = useState<Role>('participant');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const [showReset, setShowReset] = useState(false);
  const [resetEmail, setResetEmail] = useState('');
  const [resetError, setResetError] = useState('');
  const [resetSuccess, setResetSuccess] = useState('');
  const [resetLoading, setResetLoading] = useState(false);

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    // The busy button is only aria-disabled: a disabled one drops keyboard focus to the page
    // for the whole wait. So a press while busy lands here and does nothing.
    if (loading) return;
    setError('');
    setLoading(true);
    try {
      const data = await withRetry(() =>
        api.post<{ role: Role; user_id: number; user: User }>('/api/auth/login', {
          email,
          password,
          role,
        }),
      );
      login(data.role, data.user);
      const from =
        (location.state as { from?: { pathname: string } } | null)?.from?.pathname ??
        ROLE_DEFAULT[data.role];
      navigate(from, { replace: true });
    } catch (err: unknown) {
      if (isAbortError(err)) return;
      console.error('Login failed:', err);
      setError(errorMessage(err));
    } finally {
      setLoading(false);
    }
  }

  async function handleReset(e: React.FormEvent) {
    e.preventDefault();
    setResetError('');
    setResetSuccess('');
    if (!resetEmail.trim()) {
      setResetError('Please enter your email address.');
      return;
    }
    setResetLoading(true);
    try {
      const data = await api.post<{ message?: string }>('/api/auth/reset-password', {
        email: resetEmail,
        role,
      });
      setResetSuccess(data.message ?? 'Recovery email sent.');
    } catch (err: unknown) {
      setResetError(errorMessage(err));
    } finally {
      setResetLoading(false);
    }
  }

  return (
    <>
      <Navbar />
      <main
        style={{
          minHeight: '80vh',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          padding: '60px 24px',
        }}
      >
        <div style={{ width: '100%', maxWidth: '460px' }}>
          <Panel title={showReset ? 'RESET PASSWORD' : 'LOGIN'}>
            {!showReset ? (
              <p
                className="px-body-sm"
                style={{ margin: '0 0 24px 0', color: 'var(--px-muted-strong)' }}
              >
                Sign in to your FMI&#123;Codes&#125; account.
              </p>
            ) : (
              <p
                className="px-body-sm"
                style={{ margin: '0 0 24px 0', color: 'var(--px-muted-strong)' }}
              >
                Enter your email to receive a recovery link.
              </p>
            )}

            {!showReset &&
              (isMobile ? (
                // Three side-by-side buttons are too narrow for PARTICIPANT on phones (#200).
                <div style={{ marginBottom: '24px' }}>
                  <Field
                    id="login-role"
                    label="SIGN IN AS"
                  >
                    <Select
                      value={role}
                      onChange={(e) => {
                        cancelRetry();
                        setRole(e.target.value as Role);
                      }}
                    >
                      {ROLES.map((r) => (
                        <option
                          key={r}
                          value={r}
                        >
                          {ROLE_LABEL[r]}
                        </option>
                      ))}
                    </Select>
                  </Field>
                </div>
              ) : (
                <div
                  role="group"
                  aria-label="Sign in role"
                  style={{ display: 'flex', gap: '8px', marginBottom: '24px', flexWrap: 'wrap' }}
                >
                  {ROLES.map((r) => (
                    <button
                      key={r}
                      type="button"
                      className="px-btn-secondary"
                      aria-pressed={role === r}
                      onClick={() => {
                        cancelRetry();
                        setRole(r);
                      }}
                      style={{ flex: '1 1 100px', minWidth: '100px' }}
                    >
                      {ROLE_LABEL[r]}
                    </button>
                  ))}
                </div>
              ))}

            {error && !showReset && <FormAlert kind="error">{error}</FormAlert>}

            {!showReset && (
              <form
                onSubmit={handleLogin}
                noValidate
              >
                <div style={{ display: 'flex', flexDirection: 'column', gap: '20px' }}>
                  <Field
                    id="login-email"
                    label="EMAIL"
                    required
                  >
                    <Input
                      type="email"
                      required
                      value={email}
                      onChange={(e) => {
                        cancelRetry();
                        setEmail(e.target.value);
                      }}
                      placeholder="name@example.com"
                      autoComplete="email"
                    />
                  </Field>
                  <Field
                    id="login-password"
                    label="PASSWORD"
                    required
                  >
                    <Input
                      type="password"
                      required
                      value={password}
                      onChange={(e) => {
                        cancelRetry();
                        setPassword(e.target.value);
                      }}
                      placeholder="••••••••"
                      autoComplete="current-password"
                    />
                  </Field>
                  <div>
                    <Button
                      type="submit"
                      variant="primary"
                      aria-disabled={loading || undefined}
                      aria-label={retrying ? RETRYING_LABEL : undefined}
                      style={{ width: '100%', marginTop: '4px' }}
                    >
                      {retrying
                        ? retryingText(waitSeconds)
                        : loading
                          ? 'AUTHENTICATING…'
                          : 'SIGN IN'}
                    </Button>
                    <RetryNotice
                      retrying={retrying}
                      action="signing in"
                    />
                  </div>
                </div>
              </form>
            )}

            {showReset && (
              <div style={{ animation: 'fadeSlideUp 0.4s ease both' }}>
                {resetError && (
                  <FormAlert
                    kind="error"
                    style={{ marginBottom: '16px' }}
                  >
                    {resetError}
                  </FormAlert>
                )}
                {resetSuccess && (
                  <FormAlert
                    kind="success"
                    style={{ marginBottom: '16px' }}
                  >
                    {resetSuccess}
                  </FormAlert>
                )}
                <form
                  onSubmit={handleReset}
                  noValidate
                >
                  <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
                    <Field
                      id="reset-email"
                      label="EMAIL"
                      required
                    >
                      <Input
                        type="email"
                        required
                        value={resetEmail}
                        onChange={(e) => setResetEmail(e.target.value)}
                        placeholder="name@example.com"
                        disabled={!!resetSuccess}
                        autoComplete="email"
                      />
                    </Field>
                    <Button
                      type="submit"
                      variant="primary"
                      disabled={resetLoading || !!resetSuccess}
                      style={{ width: '100%' }}
                    >
                      {resetLoading ? 'SENDING…' : resetSuccess ? 'SENT' : 'SEND RECOVERY EMAIL'}
                    </Button>
                  </div>
                </form>
                <div style={{ textAlign: 'center', marginTop: '16px' }}>
                  <button
                    type="button"
                    onClick={() => setShowReset(false)}
                    className="px-btn-ghost"
                  >
                    BACK TO SIGN IN
                  </button>
                </div>
              </div>
            )}

            {!showReset && role !== 'admin' && (
              <div style={{ textAlign: 'center', marginTop: '16px' }}>
                <button
                  type="button"
                  onClick={() => {
                    cancelRetry();
                    setShowReset(true);
                    setResetEmail(email);
                  }}
                  className="px-btn-ghost"
                >
                  FORGOT PASSWORD?
                </button>
              </div>
            )}

            {role === 'participant' && (
              <p
                className="px-body-sm"
                style={{
                  textAlign: 'center',
                  marginTop: '24px',
                  color: 'var(--px-muted-strong)',
                }}
              >
                No account?{' '}
                <Link
                  to="/registration"
                  style={{
                    color: 'var(--px-teal)',
                    textDecoration: 'underline',
                    textUnderlineOffset: '4px',
                    fontFamily: 'var(--px-mono)',
                  }}
                >
                  Register here
                </Link>
              </p>
            )}
          </Panel>
        </div>
      </main>
    </>
  );
}

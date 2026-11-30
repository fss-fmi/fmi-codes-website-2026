import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { ApiError, NetworkError } from '@/lib/errors';
import LoginPage from './LoginPage';

// The backend's 429 body (backend/app/__init__.py).
const RATE_LIMITED = 'Too many requests. Wait a moment and try again.';

const post = vi.fn();

vi.mock('@/lib/api', () => ({
  default: { post: (...args: unknown[]) => post(...args) },
}));

let mobile = false;
const mediaListeners = new Set<(e: { matches: boolean }) => void>();

function setMobile(value: boolean) {
  mobile = value;
  act(() => mediaListeners.forEach((listener) => listener({ matches: value })));
}

class FakeResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

beforeEach(() => {
  mobile = false;
  mediaListeners.clear();
  post.mockReset();
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  vi.stubGlobal('matchMedia', (query: string) => ({
    get matches() {
      return mobile;
    },
    media: query,
    addEventListener: (_: string, listener: (e: { matches: boolean }) => void) =>
      mediaListeners.add(listener),
    removeEventListener: (_: string, listener: (e: { matches: boolean }) => void) =>
      mediaListeners.delete(listener),
  }));
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function renderLogin() {
  render(
    <MemoryRouter initialEntries={['/login']}>
      <Routes>
        <Route
          path="/login"
          element={<LoginPage />}
        />
        <Route
          path="/team"
          element={<p>TEAM PAGE</p>}
        />
        <Route
          path="/mentorDashboard"
          element={<p>MENTOR DASHBOARD</p>}
        />
        <Route
          path="/admin/matching"
          element={<p>MISSION CONTROL</p>}
        />
      </Routes>
    </MemoryRouter>,
  );
}

const roleSelect = () => screen.queryByRole('combobox', { name: /sign in as/i });
const roleButtons = () => screen.queryByRole('group', { name: /sign in role/i });

function signIn() {
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'user@example.com' } });
  fireEvent.change(screen.getByLabelText(/password/i), {
    target: { value: 'correct horse battery' },
  });
  fireEvent.click(screen.getByRole('button', { name: /sign in/i }));
}

test('desktop shows the three role buttons and no role dropdown', () => {
  renderLogin();
  expect(roleButtons()).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'PARTICIPANT' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  expect(roleSelect()).toBeNull();
});

test('phones show a labelled role dropdown with every role and no role buttons', () => {
  mobile = true;
  renderLogin();
  const select = roleSelect();
  expect(select).toHaveValue('participant');
  expect(
    Array.from((select as HTMLSelectElement).options).map((o) => [o.value, o.textContent]),
  ).toEqual([
    ['participant', 'PARTICIPANT'],
    ['mentor', 'MENTOR'],
    ['admin', 'ADMIN'],
  ]);
  expect(roleButtons()).toBeNull();
});

test.each([
  ['participant', 'TEAM PAGE'],
  ['mentor', 'MENTOR DASHBOARD'],
  ['admin', 'MISSION CONTROL'],
] as const)('the dropdown signs in as %s and redirects there', async (role, landing) => {
  mobile = true;
  post.mockResolvedValue({
    success: true,
    role,
    user_id: 1,
    user: { role, email: 'user@example.com' },
  });
  renderLogin();
  fireEvent.change(roleSelect()!, { target: { value: role } });
  signIn();
  expect(await screen.findByText(landing)).toBeInTheDocument();
  expect(post).toHaveBeenCalledWith('/api/auth/login', {
    email: 'user@example.com',
    password: 'correct horse battery',
    role,
  });
});

test('a refused login shows the server message', async () => {
  post.mockRejectedValue(new ApiError(401, 'Invalid email or password'));
  renderLogin();
  signIn();
  expect(await screen.findByText('Invalid email or password')).toBeInTheDocument();
});

test('a login that gets no answer shows the network message', async () => {
  post.mockRejectedValue(new NetworkError());
  renderLogin();
  signIn();
  expect(await screen.findByText('Network error. Please try again.')).toBeInTheDocument();
});

test('a rate-limited login counts down on the button and signs in on the retry', async () => {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  post.mockRejectedValueOnce(new ApiError(429, RATE_LIMITED, 1)).mockResolvedValueOnce({
    role: 'participant',
    user_id: 1,
    user: { role: 'participant', email: 'user@example.com' },
  });
  renderLogin();
  signIn();
  const button = await screen.findByRole('button', { name: 'Retrying automatically' });
  expect(button).toHaveTextContent('RETRYING… 1s');
  expect(await screen.findByText('TEAM PAGE', {}, { timeout: 3000 })).toBeInTheDocument();
  expect(post).toHaveBeenCalledTimes(2);
  expect(screen.queryByText(RATE_LIMITED)).toBeNull();
});

test('while the first request is in flight the button keeps focus but a press sends nothing', async () => {
  post.mockReturnValue(new Promise(() => {}));
  renderLogin();
  signIn();
  const button = await screen.findByRole('button', { name: 'AUTHENTICATING…' });
  expect(button).not.toBeDisabled();
  expect(button).toHaveAttribute('aria-disabled', 'true');
  fireEvent.click(button);
  expect(post).toHaveBeenCalledTimes(1);
});

test('while retrying the button keeps focus but a press sends nothing', async () => {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  post.mockRejectedValue(new ApiError(429, RATE_LIMITED, 2));
  renderLogin();
  signIn();
  const button = await screen.findByRole('button', { name: 'Retrying automatically' });
  // A disabled button drops keyboard focus to the page for the whole wait.
  expect(button).not.toBeDisabled();
  expect(button).toHaveAttribute('aria-disabled', 'true');
  fireEvent.click(button);
  fireEvent.click(button);
  expect(post).toHaveBeenCalledTimes(1);
});

test('the note and button hold steady while a retry is being sent', async () => {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  let answer: (value: unknown) => void = () => {};
  post.mockRejectedValueOnce(new ApiError(429, RATE_LIMITED, 1)).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        answer = resolve;
      }),
  );
  renderLogin();
  signIn();
  await screen.findByRole('button', { name: 'Retrying automatically' });
  await waitFor(() => expect(post).toHaveBeenCalledTimes(2), { timeout: 3000 });
  const button = screen.getByRole('button', { name: 'Retrying automatically' });
  expect(button).toHaveTextContent(/^RETRYING…$/);
  expect(screen.getByRole('status')).toHaveTextContent(/lots of people are signing in/i);
  answer({ role: 'participant', user_id: 1, user: { role: 'participant', email: 'a@b.c' } });
  expect(await screen.findByText('TEAM PAGE')).toBeInTheDocument();
});

test('the countdown is explained once in a status region that was there before it', async () => {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  post.mockRejectedValue(new ApiError(429, RATE_LIMITED, 2));
  renderLogin();
  const status = screen.getByRole('status');
  expect(status).toBeEmptyDOMElement();
  signIn();
  await screen.findByRole('button', { name: 'Retrying automatically' });
  expect(status).toHaveTextContent(/lots of people are signing in right now/i);
  expect(status).toHaveTextContent(/changing a field stops the retry/i);
  expect(status.textContent).not.toMatch(/\d/);
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'fixed@example.com' } });
  await screen.findByRole('button', { name: 'SIGN IN' });
  expect(status).toBeEmptyDOMElement();
});

test('leaving the page cancels a pending retry', async () => {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  post.mockRejectedValue(new ApiError(429, RATE_LIMITED, 1));
  renderLogin();
  signIn();
  await screen.findByRole('button', { name: 'Retrying automatically' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 1500));
  expect(post).toHaveBeenCalledTimes(1);
});

test('editing the form during the countdown drops the retry, so the old values are never sent', async () => {
  vi.spyOn(Math, 'random').mockReturnValue(0);
  post.mockRejectedValue(new ApiError(429, RATE_LIMITED, 1));
  renderLogin();
  signIn();
  await screen.findByRole('button', { name: 'Retrying automatically' });
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'fixed@example.com' } });
  expect(await screen.findByRole('button', { name: 'SIGN IN' })).not.toHaveAttribute(
    'aria-disabled',
  );
  await new Promise((resolve) => setTimeout(resolve, 1500));
  expect(post).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(RATE_LIMITED)).toBeNull();
  expect(screen.queryByText('Something went wrong. Please try again.')).toBeNull();
});

test('a rate-limited reset request shows the server message', async () => {
  post.mockRejectedValue(new ApiError(429, RATE_LIMITED));
  renderLogin();
  fireEvent.click(screen.getByRole('button', { name: /forgot password/i }));
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: 'user@example.com' } });
  fireEvent.click(screen.getByRole('button', { name: /send recovery email/i }));
  expect(await screen.findByText(RATE_LIMITED)).toBeInTheDocument();
});

test('ADMIN in the dropdown hides FORGOT PASSWORD, as the button does', () => {
  mobile = true;
  renderLogin();
  expect(screen.getByRole('button', { name: /forgot password/i })).toBeInTheDocument();
  fireEvent.change(roleSelect()!, { target: { value: 'admin' } });
  expect(screen.queryByRole('button', { name: /forgot password/i })).toBeNull();
});

const registerLink = () => screen.queryByRole('link', { name: /register here/i });

test('only PARTICIPANT offers the register link: mentors are seeded and the admin is config', () => {
  renderLogin();
  expect(registerLink()).toHaveAttribute('href', '/registration');
  fireEvent.click(screen.getByRole('button', { name: 'MENTOR' }));
  expect(registerLink()).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'ADMIN' }));
  expect(registerLink()).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: 'PARTICIPANT' }));
  expect(registerLink()).toBeInTheDocument();
});

test('the dropdown hides the register link for MENTOR and ADMIN, as the buttons do', () => {
  mobile = true;
  renderLogin();
  expect(registerLink()).toBeInTheDocument();
  fireEvent.change(roleSelect()!, { target: { value: 'mentor' } });
  expect(registerLink()).toBeNull();
  fireEvent.change(roleSelect()!, { target: { value: 'admin' } });
  expect(registerLink()).toBeNull();
});

test('the chosen role survives crossing the breakpoint both ways', () => {
  renderLogin();
  fireEvent.click(screen.getByRole('button', { name: 'MENTOR' }));

  setMobile(true);
  expect(roleButtons()).toBeNull();
  expect(roleSelect()).toHaveValue('mentor');

  fireEvent.change(roleSelect()!, { target: { value: 'admin' } });
  setMobile(false);
  expect(roleSelect()).toBeNull();
  expect(screen.getByRole('button', { name: 'ADMIN' })).toHaveAttribute('aria-pressed', 'true');
});

test('the reset view hides the dropdown, as it hides the buttons', () => {
  mobile = true;
  renderLogin();
  fireEvent.click(screen.getByRole('button', { name: /forgot password/i }));
  expect(roleSelect()).toBeNull();
  expect(roleButtons()).toBeNull();
});

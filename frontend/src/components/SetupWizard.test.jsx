import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import SetupWizard from './SetupWizard';
import { api } from '../api';

vi.mock('../api', () => ({ api: { saveSetupConfig: vi.fn(), generateSecret: vi.fn() } }));

beforeEach(() => {
  vi.clearAllMocks();
  api.saveSetupConfig.mockResolvedValue({ success: true });
});
afterEach(cleanup);

const choose = (name) => fireEvent.click(screen.getByRole('button', { name: new RegExp(name) }));
const keyField = (name) => screen.getByLabelText(`${name} API Key`);
const save = () => fireEvent.click(screen.getByRole('button', { name: 'Complete Setup' }));

it.each([
  ['OpenRouter', 'openrouter', 'TrustedRouter'],
  ['TrustedRouter', 'trustedrouter', 'OpenRouter'],
])('saves only the key typed for %s', async (name, routerType, other) => {
  render(<SetupWizard onComplete={vi.fn()} />);
  choose(other);
  fireEvent.change(keyField(other), { target: { value: 'key-of-the-other' } });
  choose(name);
  expect(keyField(name)).toHaveValue('');
  expect(screen.getByRole('button', { name: 'Complete Setup' })).toBeDisabled();

  fireEvent.change(keyField(name), { target: { value: `${routerType}-key` } });
  save();

  await waitFor(() => expect(api.saveSetupConfig).toHaveBeenCalledWith({
    router_type: routerType, [`${routerType}_api_key`]: `${routerType}-key`, auth_enabled: false,
  }));
});

it('links to the page where a TrustedRouter key is made', () => {
  render(<SetupWizard onComplete={vi.fn()} />);
  choose('TrustedRouter');
  expect(screen.getByRole('link', { name: 'trustedrouter.com/console/api-keys' }))
    .toHaveAttribute('href', 'https://trustedrouter.com/console/api-keys?utm_source=llm-council-plus');
});

it('needs no key for Ollama', async () => {
  render(<SetupWizard onComplete={vi.fn()} />);
  choose('Ollama');
  save();
  await waitFor(() => expect(api.saveSetupConfig).toHaveBeenCalledWith({
    router_type: 'ollama', auth_enabled: false,
  }));
});

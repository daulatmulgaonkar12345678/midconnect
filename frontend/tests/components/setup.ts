import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

// Unmount rendered trees and clear the DOM between tests.
afterEach(() => {
  cleanup();
});

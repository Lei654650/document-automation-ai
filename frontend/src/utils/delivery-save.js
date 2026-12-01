export async function chooseDeliveryDestination(browser, filename) {
  if (typeof browser.showSaveFilePicker !== 'function' || browser.navigator?.userActivation?.isActive === false) {
    return null;
  }
  try {
    return await browser.showSaveFilePicker({
      suggestedName: filename,
      types: [{ description: 'ZIP archive', accept: { 'application/zip': ['.zip'] } }],
    });
  } catch (error) {
    // Some browser contexts expose the picker but do not allow it. Use a
    // regular browser download in those contexts, but honor user cancellation.
    if (error?.name === 'SecurityError') return null;
    throw error;
  }
}

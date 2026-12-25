import assert from 'node:assert/strict'
import test from 'node:test'

import { formatFee, formatMinorAmount, transferPolicyDraftSchema, transferPolicyToDraft } from '../src/pages/transfer-policy-form.ts'

const draft = { amount: '37.19', currency: 'EUR', instructions: 'Contact the platform team to arrange payment.\nInclude your request reference.' }

for (const [amount, minor] of [
  ['0', 0], ['0.00', 0], ['0.01', 1], ['0.29', 29], ['0.57', 57], ['1.01', 101],
  ['12.3', 1230], [' 0012.30 ', 1230], ['37.19', 3719], ['90071992547409.91', Number.MAX_SAFE_INTEGER],
] as const) {
  test(`decimal ${amount} converts exactly to ${minor} minor units`, () => {
    // Given
    const input = { ...draft, amount }
    // When
    const result = transferPolicyDraftSchema.parse(input)
    // Then
    assert.deepEqual(result, { fee_amount_minor: minor, currency: draft.currency, instructions: draft.instructions })
  })
}

for (const amount of ['', ' ', '-1', '+1', '1.005', '1e2', '1,000.00', 'NaN', 'Infinity', '90071992547409.92']) {
  test(`invalid decimal ${JSON.stringify(amount)} cannot become a policy payload`, () => {
    // Given / When
    const result = transferPolicyDraftSchema.safeParse({ ...draft, amount })
    // Then
    assert.equal(result.success, false)
  })
}

test('currency input normalizes before the full replacement payload is constructed', () => {
  // Given
  const input = { ...draft, currency: ' gbp ' }
  // When
  const result = transferPolicyDraftSchema.parse(input)
  // Then
  assert.deepEqual(result, { fee_amount_minor: 3719, currency: 'GBP', instructions: draft.instructions })
})

for (const currency of ['', 'US', 'USDD', 'U1D', '€UR', 'CAD', 'XXX']) {
  test(`invalid currency ${JSON.stringify(currency)} blocks submission`, () => {
    // Given / When
    const result = transferPolicyDraftSchema.safeParse({ ...draft, currency })
    // Then
    assert.equal(result.success, false)
  })
}

for (const instructions of ['', ' \n\t ', 'x'.repeat(4001)]) {
  test(`instructions with ${instructions.length} characters and invalid content block submission`, () => {
    // Given / When
    const result = transferPolicyDraftSchema.safeParse({ ...draft, instructions })
    // Then
    assert.equal(result.success, false)
  })
}

test('instructions accept the exact limit and preserve user line breaks', () => {
  // Given
  const instructions = `First line\n${'x'.repeat(3989)}`
  // When
  const result = transferPolicyDraftSchema.parse({ ...draft, instructions })
  // Then
  assert.equal(result.instructions, instructions)
})

for (const currency of ['USD', 'EUR', 'GBP', 'VND', 'JPY', 'KWD'] as const) {
  for (const minor of [0, 1, 29, 3719, Number.MAX_SAFE_INTEGER]) {
    test(`server ${currency} amount ${minor} populates a lossless editable decimal`, () => {
      // Given
      const policy = { fee_amount_minor: minor, currency, instructions: draft.instructions }
      // When
      const editable = transferPolicyToDraft(policy)
      // Then
      assert.deepEqual(transferPolicyDraftSchema.parse(editable), policy)
      assert.equal(editable.amount, formatMinorAmount(minor, currency))
    })
  }
}

for (const [currency, amount, minor] of [
  ['VND', '123', 123], ['JPY', '00123', 123], ['KWD', '1.234', 1234], ['KWD', '0.001', 1],
  ['KWD', '12.3', 12300], ['USD', '0.01', 1], ['JPY', '9007199254740991', Number.MAX_SAFE_INTEGER],
  ['VND', '9007199254740991', Number.MAX_SAFE_INTEGER], ['KWD', '9007199254740.991', Number.MAX_SAFE_INTEGER],
] as const) {
  test(`${currency} ${amount} uses its currency exponent without rounding`, () => {
    // Given / When
    const result = transferPolicyDraftSchema.parse({ ...draft, currency, amount })
    // Then
    assert.equal(result.fee_amount_minor, minor)
  })
}

for (const [currency, amount] of [
  ['VND', '1.0'], ['JPY', '0.01'], ['JPY', '9007199254740992'], ['VND', '9007199254740992'],
  ['KWD', '1.2345'], ['KWD', '9007199254740.992'], ['USD', '1.001'],
] as const) {
  test(`${currency} ${amount} rejects excess precision or unsafe minor units`, () => {
    // Given / When
    const result = transferPolicyDraftSchema.safeParse({ ...draft, currency, amount })
    // Then
    assert.equal(result.success, false)
    if (!result.success) assert.deepEqual(result.error.issues[0]?.path, ['amount'])
  })
}

for (const [currency, minor, amount] of [
  ['USD', 1, '0.01'], ['EUR', 3719, '37.19'], ['GBP', 0, '0.00'], ['VND', 123, '123'],
  ['JPY', Number.MAX_SAFE_INTEGER, '9007199254740991'], ['KWD', 1, '0.001'],
  ['KWD', Number.MAX_SAFE_INTEGER, '9007199254740.991'],
] as const) {
  test(`${currency} ${minor} formats the saved amount with the currency exponent`, () => {
    // Given / When
    const result = formatMinorAmount(minor, currency)
    // Then
    assert.equal(result, amount)
  })
}

for (const [currency, minor, english, vietnamese] of [
  ['USD', 1250, '12.50', '12,50'], ['EUR', 2500, '25.00', '25,00'], ['GBP', 5, '0.05', '0,05'], ['VND', 1250000, '1,250,000', '1.250.000'],
  ['USD', Number.MAX_SAFE_INTEGER, '90,071,992,547,409.91', '90.071.992.547.409,91'],
  ['KWD', Number.MAX_SAFE_INTEGER, '9,007,199,254,740.991', '9.007.199.254.740,991'],
] as const) {
  test(`${currency} ${minor} is shown exactly, with every decimal of the currency`, () => {
    // Given / When
    const shown = [formatFee(minor, currency, 'en'), formatFee(minor, currency, 'vi')]
    // Then
    assert.deepEqual(shown, [english, vietnamese])
  })
}

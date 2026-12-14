import assert from 'node:assert/strict';
import test from 'node:test';
import {calculate, category, question, scales} from '../scales.js';

const getScale = id => scales.find(scale => scale.id === id);
const expected = [
  ['PHQ-9', 9, 27], ['GAD-7', 7, 21], ['DASS-21', 21, 126], ['PSS-10', 10, 40],
  ['ISI', 7, 28], ['WHO-5', 5, 100], ['K10', 10, 50],
];

for (const [id, count, max] of expected) {
  test(id + ' 的题数、总分范围和分段', () => {
    const scale = getScale(id);
    assert.equal(scale.items.length, count);
    const lower = scale.min ?? 0;
    const upper = scale.items.map((_, index) => lower + question(scale, index).options.length - 1);
    const lowAnswers = upper.map((value, index) => scale.reverse?.includes(index + 1) ? value : lower);
    const highAnswers = upper.map((value, index) => scale.reverse?.includes(index + 1) ? lower : value);
    assert.equal(calculate(scale, lowAnswers).score, count * lower);
    assert.equal(calculate(scale, highAnswers).score, max);
    assert.equal(scale.max, max);
    for (const bands of scale.dimensions?.map(dimension => dimension.bands) ?? [scale.bands]) {
      const maximum = scale.dimensions ? 42 : max;
      for (let score = count * lower; score <= maximum; score += 1) {
        assert.equal(bands.filter(([min, max]) => min <= score && score <= max).length, 1);
      }
    }
  });
}

test('PSS-10 只反向计算第 4、5、7、8 题', () => {
  const scale = getScale('PSS-10');
  const zero = Array(10).fill(0);
  assert.equal(calculate(scale, zero).score, 16);
  for (let index = 0; index < zero.length; index += 1) {
    const answers = [...zero];
    answers[index] = 3;
    const expected = [3, 4, 6, 7].includes(index) ? 13 : 19;
    assert.equal(calculate(scale, answers).score, expected);
  }
});

test('DASS-21 的题目归属正确，各维度各自乘二后分级', () => {
  const scale = getScale('DASS-21');
  const answers = Array(21).fill(0);
  for (const item of [3, 5, 10, 13, 16, 17, 21]) answers[item - 1] = 1;
  for (const item of [2, 4, 7, 9, 15, 19, 20]) answers[item - 1] = 2;
  for (const item of [1, 6, 8, 11, 12, 14, 18]) answers[item - 1] = 3;
  const result = calculate(scale, answers);
  assert.equal(result.score, 84);
  assert.deepEqual(result.dimensions.map(value => [value.name, value.score, category(value.score, value.bands)[2]]), [
    ['抑郁', 14, '中度'], ['焦虑', 28, '极重度'], ['压力', 42, '极重度'],
  ]);
});

test('WHO-5 原始分乘四，PHQ-9 第九题独立于总分提示求助', () => {
  assert.equal(calculate(getScale('WHO-5'), [5, 2, 2, 0, 1]).score, 40);
  const phq = calculate(getScale('PHQ-9'), [0, 0, 0, 0, 0, 0, 0, 0, 1]);
  assert.equal(phq.score, 1);
  assert.equal(phq.showSupport, true);
});

test('缺失、超范围和未作答的输入不得生成分数', () => {
  const scale = getScale('GAD-7');
  assert.throws(() => calculate(scale, [0, 0, 0, 0, 0, 0]), RangeError);
  assert.throws(() => calculate(scale, Array(7)), RangeError);
  assert.throws(() => calculate(scale, [0, 0, 0, 0, 0, 0, null]), RangeError);
  assert.throws(() => calculate(scale, [0, 0, 0, 0, 0, 0, 4]), RangeError);
});

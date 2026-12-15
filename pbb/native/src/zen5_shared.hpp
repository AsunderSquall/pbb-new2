#pragma once
// 八路 KSA 预筛。仅在编译目标支持 VBMI2、VL 和 POPCNT 时启用。
// -DPBB_ZEN5_SUBPRE8=0 可在同一台机器上与四路实现对拍。
#include "scoring_1124.hpp"
#include <cstdint>
#include <cstring>

#ifndef PBB_ZEN5_SUBPRE8
#define PBB_ZEN5_SUBPRE8 1
#endif

#if PBB_ZEN5_SUBPRE8 && PBB_HAS_AVX512 && \
    defined(__AVX512VBMI2__) && defined(__AVX512VL__) && defined(__POPCNT__)
#define PBB_HAS_ZEN5_SUBPRE8 1
#include <immintrin.h>

namespace zen5_shared {

static constexpr int BATCH_W = 8;
static constexpr int SLOT_LIMIT = 80;
static constexpr int NEEDED = 31;

// 返回值: 0 = 门控淘汰, >0 = 过一级门(1/2), -1 = 前 80 槽不足 31 项需完整复核
static inline int gate_avx512(const uint8_t* __restrict__ sbox) {
  // (val*181+160) mod 256 落在 [89,217) 等价于加 71 后最高位为零。
  const __m512i mul512 = _mm512_set1_epi16(181);
  const __m512i add71_512 = _mm512_set1_epi8(71);
  const __m512i add89_512 = _mm512_set1_epi8(89);
  const __m512i mask63_512 = _mm512_set1_epi8(63);
  const __m512i zero512 = _mm512_setzero_si512();
  constexpr __mmask64 odd_bytes = 0xAAAAAAAAAAAAAAAAULL;

  // 首轮写 64B(0..64)，进尾块时必有 count <= 30，尾块写 16B(count..count+16 <= 46 <= 80) 恒不越界。
  alignas(64) uint8_t attrs[SLOT_LIMIT];
  int prop[8];

  const __m512i x = _mm512_load_si512(reinterpret_cast<const void*>(sbox));
  const __m512i lo = _mm512_mullo_epi16(x, mul512);
  const __m512i hi = _mm512_slli_epi16(_mm512_mullo_epi16(_mm512_srli_epi16(x, 8), mul512), 8);
  const __m512i window = _mm512_add_epi8(_mm512_mask_mov_epi8(lo, odd_bytes, hi), add71_512);
  const __m512i bytes = _mm512_and_si512(_mm512_add_epi8(window, add89_512), mask63_512);
  const __mmask64 valid64 = _mm512_cmpge_epi8_mask(window, zero512);
  const int count = (int)__builtin_popcountll((unsigned long long)valid64);
  if (count != 0) {
    const __m512i packed = _mm512_maskz_compress_epi8(valid64, bytes);
    _mm512_storeu_si512(reinterpret_cast<void*>(attrs), packed);
    if (count >= NEEDED) {
      return gate_level_of(attrs, prop);
    }
  }

  const __m128i x128 = _mm_load_si128(reinterpret_cast<const __m128i*>(sbox + 64));
  const __m128i mul128 = _mm512_castsi512_si128(mul512);
  const __m128i add71_128 = _mm512_castsi512_si128(add71_512);
  const __m128i add89_128 = _mm512_castsi512_si128(add89_512);
  const __m128i mask63_128 = _mm512_castsi512_si128(mask63_512);
  const __m128i zero128 = _mm512_castsi512_si128(zero512);

  const __m128i lo128 = _mm_mullo_epi16(x128, mul128);
  const __m128i hi128 = _mm_slli_epi16(_mm_mullo_epi16(_mm_srli_epi16(x128, 8), mul128), 8);
  const __m128i win128 = _mm_add_epi8(_mm_mask_mov_epi8(lo128, 0xAAAAu, hi128), add71_128);
  const __mmask16 valid16 = _mm_cmpge_epi8_mask(win128, zero128);
  const int add_n = __builtin_popcount((unsigned)valid16);
  if (count + add_n >= NEEDED) {
    const __m128i bytes128 = _mm_and_si128(_mm_add_epi8(win128, add89_128), mask63_128);
    const __m128i packed128 = _mm_maskz_compress_epi8(valid16, bytes128);
    _mm_storeu_si128(reinterpret_cast<__m128i*>(attrs + count), packed128);
    return gate_level_of(attrs, prop);
  }
  return -1;
}

template <int W, bool CROP>
static inline void ksa_range_shared(u8_t (&v)[W][N], u8_t (&s)[W],
                                    const char* const (&ptrs)[W],
                                    int i_start, int i_end, int j_start,
                                    int name_len, int vary_start, int vary_end) {
  const int wrap = name_len + 1;
  const char* __restrict__ p0 = ptrs[0];
  int i = i_start;
  int j = j_start;
  while (i < i_end) {
    const bool is_var = (j >= vary_start && j < vary_end);
    int seg_end_j = is_var ? vary_end : (j < vary_start ? vary_start : wrap);
    int take = seg_end_j - j;
    if (i + take > i_end) take = i_end - i;
    if (!is_var) {
#pragma GCC unroll 1
      for (int k = 0; k < take; ++k) {
        const u8_t kb = (u8_t)p0[j + k];
        const int idx = i + k;
        for (int lane = 0; lane < W; ++lane) {
          const u8_t a = v[lane][idx];
          const u8_t ns = (u8_t)(s[lane] + kb + a);
          s[lane] = ns;
          if constexpr (!CROP) {
            v[lane][idx] = v[lane][ns];
          }
          v[lane][ns] = a;
        }
      }
    } else {
#pragma GCC unroll 1
      for (int k = 0; k < take; ++k) {
        const int idx = i + k;
        const int kj = j + k;
        for (int lane = 0; lane < W; ++lane) {
          const u8_t a = v[lane][idx];
          const u8_t ns = (u8_t)(s[lane] + (u8_t)ptrs[lane][kj] + a);
          s[lane] = ns;
          if constexpr (!CROP) {
            v[lane][idx] = v[lane][ns];
          }
          v[lane][ns] = a;
        }
      }
    }
    i += take;
    j += take;
    if (j == wrap) j = 0;
  }
}

// 二级子前缀 KSA 快照：把第一轮 KSA 从 chunk 公共前缀推进到末位变化字节之前，
// 每当倒数第二位进位（如每 ~600 候选）才重算一次。
struct SubPrefix {
  alignas(64) u8_t saved_val[N];
  int i_pre = 0;
  int j_pre = 0;
  u8_t s_pre = 0;
  bool valid = false;

  inline void build(const Name& base, const char* buf, int nlen, int target_i) {
    const u8_t* src = base.prefix_loaded ? base.saved_val : base.val_base2;
    memcpy(saved_val, src, N);
    int i = base.i_pre;
    int j = base.j_pre;
    u8_t s = base.s_pre;
    const int wrap = nlen + 1;
    for (; i < target_i; ++i) {
      s += (u8_t)buf[j] + saved_val[i];
      std::swap(saved_val[i], saved_val[s]);
      if (++j == wrap) j = 0;
    }
    i_pre = i;
    j_pre = j;
    s_pre = s;
    valid = true;
  }
};

template <int W>
static inline uint32_t eval_batch_shared_raw(const u8_t* __restrict__ src_val,
                                             int i_pre, int j_pre, u8_t s_pre,
                                             const char* const (&ptrs)[W],
                                             int name_len, int vary_start, int vary_end) {
  alignas(64) u8_t v[W][N];
  for (int lane = 0; lane < W; ++lane) {
    memcpy(v[lane], src_val, N);
  }
  u8_t s[W];
  for (int lane = 0; lane < W; ++lane) s[lane] = s_pre;

  ksa_range_shared<W, false>(v, s, ptrs, i_pre, N, j_pre,
                             name_len, vary_start, vary_end);

  for (int lane = 0; lane < W; ++lane) s[lane] = 0;
  ksa_range_shared<W, false>(v, s, ptrs, 0, SLOT_LIMIT, name_len,
                             name_len, vary_start, vary_end);
  const int j_tail = (name_len + SLOT_LIMIT) % (name_len + 1);
  // 第二轮从 SLOT_LIMIT 起，i 不会再被顺序读取，且门控只读前 80 槽。
  // 保留写入 s 的操作即可，后续游标和前 80 槽仍与完整交换相同。
  ksa_range_shared<W, true>(v, s, ptrs, SLOT_LIMIT, N, j_tail,
                            name_len, vary_start, vary_end);

  uint32_t mask = 0;
  for (int lane = 0; lane < W; ++lane) {
    if (gate_avx512(v[lane]) != 0) mask |= (1u << lane);
  }
  return mask;
}

// 字节区间均为左闭右开。末位进位时，整段变量都可能变化。
struct Layout {
  int begin, end;
  int last_begin, last_end;
  uint64_t radix;
};

template<class Advance, class Score>
inline uint64_t consume_batches(const Name& base, char* buf, int len, uint64_t i, uint64_t end,
                                Advance advance, Score score, Layout layout) {
  alignas(64) char batch[BATCH_W][512];
  const char* ptrs[BATCH_W];
  for (int lane = 0; lane < BATCH_W; ++lane) ptrs[lane] = batch[lane];
#if defined(PBB_ENCODING_COPY) && PBB_ENCODING_COPY
  const int bytes = len < 64 ? 64 : len + 1;
#else
  const int bytes = len + 1;
#endif
  // KSA 从末尾的零字节开始，所以固定前缀比字节偏移多一步。
  const int target = std::min(N, layout.last_begin + 1);
  SubPrefix sub;
  for (; end - i >= BATCH_W; i += BATCH_W) {
    const uint64_t remaining = layout.radix - i % layout.radix;
    const bool shared = remaining >= BATCH_W;
    const bool extend = shared && target > base.i_pre;
    if (extend && !sub.valid) sub.build(base, buf, len, target);
    for (int lane = 0; lane < BATCH_W; ++lane) {
      memcpy(batch[lane], buf, bytes);
      advance();
    }
    const auto* initial = base.prefix_loaded ? base.saved_val : base.val_base2;
    uint32_t mask = eval_batch_shared_raw<BATCH_W>(
        extend ? sub.saved_val : initial, extend ? sub.i_pre : base.i_pre,
        extend ? sub.j_pre : base.j_pre, extend ? sub.s_pre : base.s_pre,
        ptrs, len, shared ? layout.last_begin : layout.begin,
        shared ? layout.last_end : layout.end);
    // 恰好在批末进位时，本批仍共享前缀，下一批必须重新构建。
    if (remaining <= BATCH_W) sub.valid = false;
    while (mask) {
      score(ptrs[__builtin_ctz(mask)], len);
      mask &= mask - 1;
    }
  }
  return i;
}

}  // namespace zen5_shared
#endif

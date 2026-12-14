import './winter.css'

/** Decorative SVGs stay behind page content and never capture pointer input. */
export function WinterDecorations() {
  return (
    <div className="winter-decor" aria-hidden="true">
      <svg
        className="winter-garland"
        viewBox="0 0 1200 42"
        preserveAspectRatio="none"
        focusable="false"
      >
        <path
          className="winter-garland-wire"
          d="M-20 1 Q50 31 120 4 Q190 31 260 4 Q330 31 400 4 Q470 31 540 4 Q610 31 680 4 Q750 31 820 4 Q890 31 960 4 Q1030 31 1100 4 Q1170 31 1240 1"
        />
        {[50, 190, 330, 470, 610, 750, 890, 1030, 1170].map((x, index) => (
          <g key={x} className={'winter-garland-light winter-light-' + (index % 3)}>
            <path d={'M' + x + ' 16v4'} />
            <path d={'M' + (x - 3) + ' 20h6v4c0 3-6 3-6 0z'} />
          </g>
        ))}
      </svg>
      <svg className="winter-forest" viewBox="0 0 340 228" fill="none" focusable="false">
        <g className="winter-pine">
          <path d="M87 36 62 70h12L48 106h17l-32 43h38l-23 32h79l-23-32h37l-32-43h17L99 70h13L87 36Z" />
          <path d="M87 181v28M71 209h33M76 84l12 6 13-6M64 121l23 8 24-8M57 159l30 8 31-8" />
          <path d="m87 17 3 8 9 1-7 6 2 9-7-5-8 5 3-9-7-6 9-1 3-8Z" />
        </g>
        <g className="winter-pine winter-pine-small">
          <path d="m163 89-22 31h12l-26 35h15l-29 38h100l-30-38h15l-26-35h12l-21-31ZM163 194v17" />
        </g>
        <g className="winter-present">
          <path d="M220 153h66v54h-66zM215 145h76v14h-76zM249 146v61M257 146v61" />
          <path d="M253 145c-13 0-25-3-25-13 0-11 20-8 25 13Zm0 0c13 0 25-3 25-13 0-11-20-8-25 13Z" />
        </g>
        <g className="winter-snowflake">
          <path d="M231 63v24M219 69l24 12M219 81l24-12M229 65l2 3 3-3M229 85l2-3 3 3M207 113v12M201 116l12 6M201 122l12-6" />
        </g>
      </svg>
      <svg className="winter-parcel" viewBox="0 0 176 174" fill="none" focusable="false">
        <g className="winter-present">
          <path d="M39 89h87v62H39zM33 78h99v17H33zM78 80v71M88 80v71" />
          <path d="M83 78c-16 0-31-5-31-17 0-14 25-10 31 17Zm0 0c16 0 31-5 31-17 0-14-25-10-31 17Z" />
        </g>
        <g className="winter-snowflake">
          <path d="M135 31v21M125 36l20 11M125 47l20-11M25 51v12M19 54l12 6M19 60l12-6" />
          <path d="m119 115 3 7 8 1-6 5 2 8-7-4-7 4 2-8-6-5 8-1 3-7Z" />
        </g>
      </svg>
    </div>
  )
}

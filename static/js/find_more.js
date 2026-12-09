// Find more slides: run one finished video again with another detection
// level -- for when it found too few slides (or too many).
//
// The slider moves between five levels: strict, default, relaxed, loose,
// and "every N seconds", which ignores the change detector altogether. Each
// move asks the server for an estimate from the job's saved scan (no video
// is decoded; it takes milliseconds) and shows how many slides that would
// find, before duplicates are removed, as a count and as ticks along the
// video. "Advanced" shows the values the level means; changing one pins it
// for this job. Apply queues the job: it skips the scan and the download,
// so it is quick.
//
// "Prepare every level" makes that run capture for Strict through Loose at
// once. A job captured that way (job.all_levels) switches between those
// levels without running at all: the estimate is then the exact slide
// count, Apply becomes "Switch level", and Review stays open on the new
// level. Every N seconds and pinned knobs still run the video again.
//
// Opened from a job's card (made prominent when 0 or 1 slides were found)
// and from Review.
const FindMore = {
  job: null,
  // The level's index on the slider; LEVELS[index] is what the server knows.
  LEVELS: [ "strict" , "default" , "relaxed" , "loose" , "interval" ],
  // knob -> input type, in the order the advanced panel lists them.
  KNOBS: {
    coarse_diff_thresh: "number",
    gradual_min_area: "number",
    min_slide_sec: "number",
    noise_filter: "checkbox",
    noise_min_rate: "number",
    region_min_diff: "number",
  },
  knobs: {},
  timer: null,
  asked: 0,

  init() {
    const dialog = Dom.get( "find-more-dialog" );
    Dom.get( "find-more-cancel" ).addEventListener( "click" , function () { dialog.close(); } );
    Dom.get( "find-more-form" ).addEventListener( "submit" , this.apply.bind( this ) );
    Dom.get( "find-more-level" ).addEventListener( "input" , function () {
      FindMore.knobs = {};
      FindMore.renderLevel();
      FindMore.estimateSoon();
    } );
    Dom.get( "find-more-interval" ).addEventListener( "input" , function () { FindMore.estimateSoon(); } );
    Dom.get( "find-more-reset" ).addEventListener( "click" , function () {
      FindMore.knobs = {};
      FindMore.renderLevel();
      FindMore.estimateSoon();
    } );
    this.buildKnobs();
    Dom.get( "review-find-more" ).addEventListener( "click" , function () {
      if ( Review.job ) FindMore.open( Review.job );
    } );
  },

  // The advanced panel's inputs, built once; values come from each estimate.
  buildKnobs() {
    const box = Dom.get( "find-more-knobs" );
    Object.keys( this.KNOBS ).forEach( function ( knob ) {
      const kind = FindMore.KNOBS[ knob ];
      const id = "find-more-knob-" + knob;
      const attrs = { type: kind , id: id , "data-knob": knob };
      // Any value is allowed (a level's values are rarely whole steps);
      // the server checks the range.
      if ( kind === "number" ) {
        attrs.step = "any";
        attrs.min = "0";
      }
      const input = Dom.el( "input" , {
        class: kind === "checkbox" ? "form-check-input" : "form-control form-control-sm",
        attrs: attrs,
        on: { change: function () { FindMore.pinKnob( knob , input ); } },
      } );
      box.appendChild( Dom.el( "div" , { class: "find-more-knob" , children: [
        Dom.el( "label" , { class: "small" , text: I18n.get( "find_more.knob_" + knob ) , attrs: { for: id } } ),
        input,
        Dom.el( "span" , { class: "small text-body-secondary" , text: I18n.get( "find_more.knob_" + knob + "_help" ) } ),
      ] } ) );
    } );
  },

  pinKnob( knob , input ) {
    if ( input.type === "checkbox" ) {
      this.knobs[ knob ] = input.checked;
    } else {
      const value = Number( input.value );
      if ( input.value === "" || !Number.isFinite( value ) ) delete this.knobs[ knob ];
      else this.knobs[ knob ] = value;
    }
    this.renderLevel();
    this.estimateSoon();
  },

  open( job ) {
    this.job = job;
    const detect = job.detect || { level: "default" };
    let index = this.LEVELS.indexOf( detect.level );
    if ( index < 0 ) index = 1;
    // Few slides found: start one step looser, which is what was wanted.
    const few = job.status === "ready" && ( job.slide_count || 0 ) <= 1 && index === 1;
    if ( few ) index = 2;
    this.knobs = few ? {} : Object.assign( {} , detect.knobs || {} );
    Dom.get( "find-more-level" ).value = String( index );
    Dom.get( "find-more-interval" ).value = String( detect.interval_sec || 10 );
    Dom.text( Dom.get( "find-more-title" ) , job.title );
    const banner = Dom.get( "find-more-banner" );
    Dom.text( banner , few ? I18n.format( job.slide_count ? "find_more.banner_one" : "find_more.banner_none" , {} ) : "" );
    Dom.show( banner , few );
    Dom.show( Dom.get( "find-more-error" ) , false );
    Dom.get( "find-more-advanced" ).open = Object.keys( this.knobs ).length > 0;
    Dom.get( "find-more-all-levels" ).checked = false;
    this.renderLevel();
    const dialog = Dom.get( "find-more-dialog" );
    if ( !dialog.open ) dialog.showModal();
    this.estimate();
  },

  level() {
    return this.LEVELS[ Number( Dom.get( "find-more-level" ).value ) ] || "default";
  },

  choice() {
    const choice = { level: this.level() };
    if ( choice.level === "interval" ) choice.interval_sec = Number( Dom.get( "find-more-interval" ).value ) || 10;
    if ( Object.keys( this.knobs ).length ) choice.knobs = Object.assign( {} , this.knobs );
    return choice;
  },

  // A level every-level capture covers: not "every N seconds", no knobs.
  plain() {
    return this.level() !== "interval" && Object.keys( this.knobs ).length === 0;
  },

  // Whether applying switches level at once instead of running.
  instant() {
    return Boolean( this.job && this.job.all_levels ) && this.plain();
  },

  renderLevel() {
    const level = this.level();
    Dom.text( Dom.get( "find-more-level-help" ) , I18n.get( "find_more.help_" + level ) );
    Dom.show( Dom.get( "find-more-interval-row" ) , level === "interval" );
    // "Every N seconds" ignores the detector, so its thresholds mean nothing.
    Dom.show( Dom.get( "find-more-advanced" ) , level !== "interval" );
    const instant = this.instant();
    Dom.show( Dom.get( "find-more-all-row" ) , !instant && this.plain() );
    Dom.text( Dom.get( "find-more-note" ) , I18n.get( instant ? "find_more.switch_note" : "find_more.reset_note" ) );
    Dom.text( Dom.get( "find-more-go" ) , I18n.get( instant ? "find_more.switch_button" : "find_more.apply_button" ) );
  },

  estimateSoon() {
    clearTimeout( this.timer );
    this.timer = setTimeout( function () { FindMore.estimate(); } , 200 );
  },

  async estimate() {
    const job = this.job;
    if ( !job ) return;
    const asked = ++this.asked;
    let answer;
    try {
      answer = await Api.previewDetect( job.id , this.choice() );
    } catch ( error ) {
      if ( asked !== this.asked ) return;
      Dom.text( Dom.get( "find-more-estimate" ) , error.message );
      Dom.clear( Dom.get( "find-more-strip" ) );
      return;
    }
    // A slower, older answer must not overwrite a newer one.
    if ( asked !== this.asked ) return;
    this.fillKnobs( answer.values || {} );
    const line = Dom.get( "find-more-estimate" );
    if ( !answer.available ) {
      Dom.text( line , I18n.get( "find_more.no_estimate" ) );
      Dom.clear( Dom.get( "find-more-strip" ) );
      return;
    }
    Dom.text( line , I18n.format( answer.exact ? "find_more.exact" : "find_more.estimate" , { count: answer.estimate , now: job.slide_count || 0 } ) );
    this.drawStrip( answer.times || [] , job.duration_sec || 0 );
  },

  // Each knob shows the value this choice means, pinned or not.
  fillKnobs( values ) {
    Object.keys( this.KNOBS ).forEach( function ( knob ) {
      const input = Dom.get( "find-more-knob-" + knob );
      if ( !input || document.activeElement === input ) return;
      if ( input.type === "checkbox" ) input.checked = Boolean( values[ knob ] );
      else if ( values[ knob ] !== undefined ) input.value = String( values[ knob ] );
      input.classList.toggle( "is-pinned" , Object.prototype.hasOwnProperty.call( FindMore.knobs , knob ) );
    } );
  },

  // A tick along the video for every capture the choice would make.
  drawStrip( times , duration ) {
    const strip = Dom.get( "find-more-strip" );
    Dom.clear( strip );
    if ( !duration ) return;
    times.forEach( function ( t ) {
      const tick = Dom.el( "span" , { class: "find-more-tick" } );
      tick.style.left = ( Math.min( 1 , Math.max( 0 , t / duration ) ) * 100 ).toFixed( 2 ) + "%";
      strip.appendChild( tick );
    } );
  },

  async apply( event ) {
    event.preventDefault();
    const job = this.job;
    if ( !job ) return;
    const button = Dom.get( "find-more-go" );
    button.disabled = true;
    const choice = this.choice();
    if ( this.plain() && Dom.get( "find-more-all-levels" ).checked ) choice.all_levels = true;
    const before = ( job.detect && job.detect.level ) || "default";
    let answer;
    try {
      answer = await Api.redetectJob( job.id , choice );
    } catch ( error ) {
      Dom.text( Dom.get( "find-more-error" ) , error.message );
      Dom.show( Dom.get( "find-more-error" ) , true );
      button.disabled = false;
      return;
    }
    button.disabled = false;
    Dom.get( "find-more-dialog" ).close();
    const review = Dom.get( "review-dialog" );
    if ( answer && answer.switched ) {
      // No run: the slides are already there. Review stays open on them.
      Review.switched( job.id , before , choice.level );
      Jobs.refresh();
      return;
    }
    if ( review.open ) review.close();
    Jobs.refresh();
  },
};

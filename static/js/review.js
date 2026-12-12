// Review: every slide a job extracted, as a grid.
//
// Picking slides works like checkboxes: click adds a slide to the selection
// or takes it out (Ctrl/Cmd-click does the same), Shift-click adds the range
// from the last slide clicked, Ctrl-A selects all. A click never clears the
// rest of the selection; Escape or "Select none" does. "Leave out" / "Include" -- or X -- then
// apply to the selection, and "Keep only selected" makes the deck exactly
// the selection. Every change saves at once and says so in the dialog
// (errors too: the page's error banner is hidden behind it). Double-click or "View" opens a slide full size,
// where the arrow keys move between slides and X toggles that one.
//
// Crop: one rectangle, as fractions of the frame, cuts every slide down to
// the slide area. Thumbnails are always the whole frame and the grid shows
// the crop by positioning them inside tiles of the crop's shape (Dom.cropTo),
// so a crop drawn or detected but not applied yet previews on every slide at
// once. Applying it re-cuts the slide images on the server.
//
// "Reset to detected" puts every slide back in or out of the deck as
// detection chose (Ctrl+Z undoes it), for when a click went astray.
//
// Adjust time (in the full-size view, see Retime below) moves one slide to
// another frame of the video.
//
// Level: a video captured at every level (job.all_levels, see find_more.js)
// shows a slider beside its detection level. Moving it switches level at
// once, with no run: the grid shows that level's slides, slides left out or
// brought back by hand keep that choice, and Ctrl+Z switches back.
//
// Exclusions, moved slides and the crop are saved on the server, so closing
// this and exporting later still honours them.
const Review = {
  job: null,
  index: 0,
  selected: new Set(),
  anchor: null,
  // A crop being previewed, not applied yet: [x0, y0, x1, y1].
  draft: null,
  busy: false,
  note: "",
  // Level slider: its pending switch, and a count so only the newest
  // answer redraws the grid.
  levelTimer: null,
  levelAsked: 0,

  init() {
    const dialog = Dom.get( "review-dialog" );
    Dom.get( "review-close" ).addEventListener( "click" , function () { dialog.close(); } );
    Dom.get( "review-convert" ).addEventListener( "click" , function () {
      const job = Review.job;
      dialog.close();
      if ( job ) Export.prompt( [ job ] );
    } );
    dialog.addEventListener( "close" , function () {
      Review.draft = null;
      Jobs.refresh();
    } );
    // Escape clears a selection before it closes the dialog.
    dialog.addEventListener( "cancel" , function ( event ) {
      if ( Review.selected.size > 0 ) {
        event.preventDefault();
        Review.selectNone();
      }
    } );
    dialog.addEventListener( "keydown" , function ( event ) {
      if ( event.target.closest( "input, textarea" ) ) return;
      if ( ( event.ctrlKey || event.metaKey ) && ( event.key === "a" || event.key === "A" ) ) {
        event.preventDefault();
        Review.selectAll();
      } else if ( ( event.key === "x" || event.key === "X" ) && !event.ctrlKey && !event.metaKey ) {
        event.preventDefault();
        Review.toggleSelected();
      }
    } );
    // Shift-click would otherwise select the page's text as well.
    Dom.get( "review-grid" ).addEventListener( "mousedown" , function ( event ) {
      if ( event.shiftKey ) event.preventDefault();
    } );

    Dom.get( "review-exclude" ).addEventListener( "click" , function () { Review.setSelectedExcluded( true ); } );
    Dom.get( "review-include" ).addEventListener( "click" , function () { Review.setSelectedExcluded( false ); } );
    Dom.get( "review-keep-only" ).addEventListener( "click" , function () { Review.keepOnlySelected(); } );
    Dom.get( "review-select-all" ).addEventListener( "click" , function () { Review.selectAll(); } );
    Dom.get( "review-select-none" ).addEventListener( "click" , function () { Review.selectNone(); } );
    Dom.get( "review-reset" ).addEventListener( "click" , function () { Review.resetSelection(); } );

    Dom.get( "review-level" ).addEventListener( "input" , function ( event ) {
      const level = FindMore.LEVELS[ Number( event.target.value ) ];
      Review.renderLevelName( level );
      clearTimeout( Review.levelTimer );
      Review.levelTimer = setTimeout( function () { Review.switchLevel( level ); } , 250 );
    } );

    Dom.get( "review-crop-draw" ).addEventListener( "click" , function () { Review.drawCrop(); } );
    Dom.get( "review-crop-detect" ).addEventListener( "click" , function () { Review.detectCrop(); } );
    Dom.get( "review-crop-remove" ).addEventListener( "click" , function () { Review.saveCrop( null ); } );
    Dom.get( "review-crop-apply" ).addEventListener( "click" , function () { Review.saveCrop( Review.draft ); } );
    Dom.get( "review-crop-cancel" ).addEventListener( "click" , function () { Review.previewCrop( null ); } );

    const lightbox = Dom.get( "lightbox" );
    Dom.get( "lightbox-close" ).addEventListener( "click" , function () { lightbox.close(); } );
    Dom.get( "lightbox-prev" ).addEventListener( "click" , function () { Review.step( -1 ); } );
    Dom.get( "lightbox-next" ).addEventListener( "click" , function () { Review.step( 1 ); } );
    Dom.get( "lightbox-toggle" ).addEventListener( "click" , function () { Review.toggle( Review.index ); } );
    Dom.get( "lightbox-retime" ).addEventListener( "click" , function () { Retime.start( Review.index ); } );
    lightbox.addEventListener( "keydown" , function ( event ) {
      if ( Retime.active ) { Retime.key( event ); return; }
      if ( event.key === "ArrowLeft" ) { event.preventDefault(); Review.step( -1 ); }
      if ( event.key === "ArrowRight" ) { event.preventDefault(); Review.step( 1 ); }
      if ( event.key === "x" || event.key === "X" ) {
        event.preventDefault();
        event.stopPropagation();   // not the review dialog's X, which acts on the selection
        Review.toggle( Review.index );
      }
    } );
    // Clicking the dark backdrop (the dialog itself, not its contents) closes it.
    lightbox.addEventListener( "click" , function ( event ) {
      if ( event.target === lightbox && !Retime.active ) lightbox.close();
    } );
    // Escape while re-timing leaves the slide as it was, not the view.
    lightbox.addEventListener( "cancel" , function ( event ) {
      if ( !Retime.active ) return;
      event.preventDefault();
      Retime.stop();
    } );
    lightbox.addEventListener( "close" , function () { Retime.stop(); } );

    CropEditor.init();
    Retime.init();
  },

  async open( jobId ) {
    let job;
    try {
      job = await Api.getJob( jobId );
    } catch ( error ) {
      App.showError( error.message );
      return;
    }
    this.job = job;
    this.selected = new Set();
    this.anchor = null;
    this.draft = null;
    this.note = "";
    this.say( "" );
    Dom.text( Dom.get( "review-title" ) , job.title );
    const source = Dom.get( "review-source" );
    const sourceUrl = Api.sourceUrl( job );
    source.href = sourceUrl || "#";
    Dom.text( source , sourceUrl );
    Dom.show( source , Boolean( sourceUrl ) );
    const level = ( job.detect && job.detect.level ) || "default";
    this.renderLevelName( level );
    Dom.show( Dom.get( "review-level-box" ) , Boolean( job.all_levels ) && level !== "interval" );
    if ( job.all_levels ) Dom.get( "review-level" ).value = String( Math.max( 0 , FindMore.LEVELS.indexOf( level ) ) );
    Dom.show( Dom.get( "review-find-more" ) , Boolean( job.can_rerun ) );
    this.renderGrid();
    this.renderCount();
    const dialog = Dom.get( "review-dialog" );
    if ( !dialog.open ) dialog.showModal();
  },

  renderLevelName( level ) {
    Dom.text( Dom.get( "review-detect-status" ) , I18n.format( "review.detect_status" , {
      level: I18n.get( "find_more.level_" + level ) } ) );
  },

  // The level slider moved: switch, then show the new level's slides.
  async switchLevel( level ) {
    if ( Jobs.readOnly() ) return;
    const job = this.job;
    if ( !job ) return;
    const before = ( job.detect && job.detect.level ) || "default";
    if ( level === before ) return;
    const asked = ++this.levelAsked;
    try {
      await Api.redetectJob( job.id , { level: level } );
    } catch ( error ) {
      if ( asked !== this.levelAsked ) return;
      this.renderLevelName( before );
      Dom.get( "review-level" ).value = String( FindMore.LEVELS.indexOf( before ) );
      this.say( I18n.format( "review.save_failed" , { error: error.message } ) , true );
      return;
    }
    if ( asked !== this.levelAsked ) return;
    await this.switched( job.id , before , level );
  },

  // A job now shows another level (from the slider or Find more slides):
  // redraw Review if it is open on it, and let Ctrl+Z switch back.
  async switched( jobId , before , level ) {
    await this.showLevel( jobId , level );
    const apply = async function ( value ) {
      await Api.redetectJob( jobId , { level: value } );
      await Review.showLevel( jobId , value );
      Jobs.refresh();
    };
    Undo.record( {
      label: I18n.get( "undo.level" ),
      undo: function () { return apply( before ); },
      redo: function () { return apply( level ); },
    } );
  },

  async showLevel( jobId , level ) {
    if ( !this.job || this.job.id !== jobId || !Dom.get( "review-dialog" ).open ) return;
    await this.open( jobId );
    this.say( I18n.format( "review.saved_level" , {
      level: I18n.get( "find_more.level_" + level ) , count: this.job.slides.length } ) );
  },

  renderCount() {
    const job = this.job;
    const included = job.slides.filter( function ( slide ) { return !slide.excluded; } ).length;
    job.included_count = included;
    Dom.text( Dom.get( "review-count" ) , I18n.format( "review.count" , { included: included , total: job.slides.length } ) );
    Dom.get( "review-convert" ).disabled = included === 0 || this.busy;
    Dom.get( "review-reset" ).disabled = !this.changedFromDetected();
  },

  // Whether any slide is in or out of the deck other than detection chose.
  changedFromDetected() {
    return this.job.slides.some( function ( slide ) { return slide.excluded !== slide.auto_excluded; } );
  },

  // A moved slide shows the moment it now captures.
  moved( slide ) {
    return Math.abs( slide.captured_sec - slide.auto_captured_sec ) > 0.0005;
  },

  caption( slide ) {
    if ( this.moved( slide ) ) {
      return I18n.format( "review.caption_moved" , { n: slide.n , time: Retime.label( slide.captured_sec ) } );
    }
    return I18n.format( "review.caption" , { n: slide.n , time: I18n.clock( slide.start_sec ) } );
  },

  renderGrid() {
    const grid = Dom.get( "review-grid" );
    Dom.clear( grid );
    this.job.slides.forEach( function ( slide , index ) {
      const image = Dom.el( "img" , { attrs: { src: Api.thumbUrl( Review.job , slide.n ) , alt: "" , loading: "lazy" , draggable: "false" } } );
      const frame = Dom.el( "button" , {
        class: "tile-image",
        attrs: {
          type: "button",
          "aria-pressed": "false",
          "aria-label": I18n.format( "review.toggle_label" , { n: slide.n } ),
        },
        on: {
          click: function ( event ) { Review.pick( index , event ); },
          dblclick: function () { Review.showLarge( index ); },
          // On a Mac, Ctrl-click opens the context menu instead of clicking.
          contextmenu: function ( event ) {
            if ( !event.ctrlKey ) return;
            event.preventDefault();
            Review.pick( index , event );
          },
        },
        children: [
          image,
          Dom.el( "span" , { class: "tile-badge" , text: Review.badge( slide ) } ),
          Dom.el( "span" , { class: "tile-check" , text: "✓" , attrs: { "aria-hidden": "true" } } ),
        ],
      } );
      const tile = Dom.el( "figure" , { class: "slide-tile" + ( slide.excluded ? " is-excluded" : "" ) , children: [
        frame,
        Dom.el( "figcaption" , { children: [
          Dom.el( "span" , { class: "small" , text: Review.caption( slide ) } ),
          Dom.el( "button" , {
            class: "btn btn-sm btn-outline-secondary",
            text: I18n.get( "review.view_button" ),
            attrs: { type: "button" },
            on: { click: function () { Review.showLarge( index ); } },
          } ),
        ] } ),
      ] } );
      slide._tile = tile;
      slide._frame = frame;
      slide._image = image;
      grid.appendChild( tile );
    } );
    this.paintSelection();
    this.paintCrop();
  },

  // --- Selection --------------------------------------------------------

  pick( index , event ) {
    if ( event.shiftKey && this.anchor !== null ) {
      const from = Math.min( this.anchor , index );
      const to = Math.max( this.anchor , index );
      for ( let i = from ; i <= to ; i += 1 ) this.selected.add( i );
    } else {
      if ( this.selected.has( index ) ) this.selected.delete( index );
      else this.selected.add( index );
    }
    this.anchor = index;
    this.paintSelection();
  },

  selectAll() {
    this.selected = new Set( this.job.slides.map( function ( slide , index ) { return index; } ) );
    this.paintSelection();
  },

  selectNone() {
    this.selected = new Set();
    this.anchor = null;
    this.paintSelection();
  },

  paintSelection() {
    const selected = this.selected;
    this.job.slides.forEach( function ( slide , index ) {
      if ( !slide._tile ) return;
      slide._tile.classList.toggle( "is-selected" , selected.has( index ) );
      slide._frame.setAttribute( "aria-pressed" , selected.has( index ) ? "true" : "false" );
    } );
    const count = selected.size;
    Dom.text( Dom.get( "review-selected" ) ,
      count ? I18n.format( "review.selected" , { count: count } ) : I18n.get( "review.selected_none" ) );
    Dom.get( "review-exclude" ).disabled = count === 0;
    Dom.get( "review-include" ).disabled = count === 0;
    Dom.get( "review-keep-only" ).disabled = count === 0;
    Dom.get( "review-select-none" ).disabled = count === 0;
  },

  // X: leave the selection out, or bring it back if it is all left out.
  toggleSelected() {
    if ( Jobs.readOnly() ) return;
    if ( this.selected.size === 0 ) return;
    const slides = this.job.slides;
    const allOut = Array.from( this.selected ).every( function ( index ) { return slides[ index ].excluded; } );
    this.setSelectedExcluded( !allOut );
  },

  // A line under the toolbars: what was just saved, or why it wasn't.
  say( message , failed ) {
    const line = Dom.get( "review-feedback" );
    Dom.text( line , message );
    line.classList.toggle( "is-error" , Boolean( failed ) );
    Dom.show( line , Boolean( message ) );
  },

  // Set `excluded` on the slides at these indices, saving it; returns how
  // many actually changed. Shown at once, put back if the server says no.
  async setExcludedAt( indices , excluded ) {
    if ( Jobs.readOnly() ) return;
    const slides = this.job.slides;
    const changing = indices.filter( function ( index ) { return slides[ index ].excluded !== excluded; } );
    if ( changing.length === 0 ) return 0;
    const set = function ( value ) {
      changing.forEach( function ( index ) {
        slides[ index ].excluded = value;
        Review.paint( index );
      } );
    };
    set( excluded );
    const jobId = this.job.id;
    const numbers = changing.map( function ( index ) { return slides[ index ].n; } );
    try {
      await Api.setSlidesExcluded( jobId , numbers , excluded );
    } catch ( error ) {
      set( !excluded );
      throw error;
    }
    this.recordExcluded( jobId , numbers , excluded );
    return changing.length;
  },

  // Ctrl+Z for a slide choice, from Review or after it has closed: the
  // server is told either way, and the open grid follows.
  recordExcluded( jobId , numbers , excluded ) {
    const apply = async function ( value ) {
      await Api.setSlidesExcluded( jobId , numbers , value );
      Review.showExcluded( jobId , numbers , value );
    };
    Undo.record( {
      label: I18n.get( "undo.slides" ),
      merge: "review-slides-" + jobId + "-" + numbers.join( "," ),
      undo: function () { return apply( !excluded ); },
      redo: function () { return apply( excluded ); },
    } );
  },

  showExcluded( jobId , numbers , excluded ) {
    if ( !this.job || this.job.id !== jobId || !Dom.get( "review-dialog" ).open ) return;
    this.job.slides.forEach( function ( slide , index ) {
      if ( numbers.indexOf( slide.n ) < 0 ) return;
      slide.excluded = excluded;
      Review.paint( index );
    } );
  },

  async setSelectedExcluded( excluded ) {
    if ( Jobs.readOnly() ) return;
    if ( this.selected.size === 0 ) return;
    const chosen = Array.from( this.selected ).sort( function ( a , b ) { return a - b; } );
    try {
      const count = await this.setExcludedAt( chosen , excluded );
      if ( count === 0 ) this.say( I18n.get( excluded ? "review.already_out" : "review.already_in" ) );
      else this.say( I18n.format( excluded ? "review.saved_out" : "review.saved_in" , { count: count } ) );
    } catch ( error ) {
      this.say( I18n.format( "review.save_failed" , { error: error.message } ) , true );
    }
  },

  // Every slide back to detection's choice. Ctrl+Z puts the choice made
  // by hand back.
  async resetSelection() {
    if ( Jobs.readOnly() ) return;
    // No question first: like every choice here it saves at once, and
    // Ctrl+Z takes it back.
    if ( !this.changedFromDetected() ) return;
    const jobId = this.job.id;
    const slides = this.job.slides;
    const out = slides.filter( function ( slide ) { return slide.excluded; } ).map( function ( slide ) { return slide.n; } );
    const kept = slides.filter( function ( slide ) { return !slide.excluded; } ).map( function ( slide ) { return slide.n; } );
    const detected = function () {
      if ( !Review.job || Review.job.id !== jobId || !Dom.get( "review-dialog" ).open ) return;
      Review.job.slides.forEach( function ( slide , index ) {
        slide.excluded = slide.auto_excluded;
        Review.paint( index );
      } );
    };
    try {
      const saved = await Api.resetSlides( jobId );
      detected();
      this.say( I18n.format( "review.saved_reset" , { count: saved.included_count } ) );
    } catch ( error ) {
      this.say( I18n.format( "review.save_failed" , { error: error.message } ) , true );
      return;
    }
    Undo.record( {
      label: I18n.get( "undo.slides_reset" ),
      undo: async function () {
        if ( out.length ) await Api.setSlidesExcluded( jobId , out , true );
        if ( kept.length ) await Api.setSlidesExcluded( jobId , kept , false );
        Review.showExcluded( jobId , out , true );
        Review.showExcluded( jobId , kept , false );
      },
      redo: async function () {
        await Api.resetSlides( jobId );
        detected();
      },
    } );
  },

  // The deck becomes exactly the selection.
  async keepOnlySelected() {
    if ( Jobs.readOnly() ) return;
    if ( this.selected.size === 0 ) return;
    const selected = this.selected;
    const all = this.job.slides.map( function ( slide , index ) { return index; } );
    try {
      await this.setExcludedAt( all.filter( function ( index ) { return selected.has( index ); } ) , false );
      await this.setExcludedAt( all.filter( function ( index ) { return !selected.has( index ); } ) , true );
      this.say( I18n.format( "review.saved_only" , { count: selected.size } ) );
    } catch ( error ) {
      this.say( I18n.format( "review.save_failed" , { error: error.message } ) , true );
    }
  },

  async toggle( index ) {
    if ( Jobs.readOnly() ) return;
    const slide = this.job.slides[ index ];
    if ( !slide ) return;
    const next = !slide.excluded;
    slide.excluded = next;   // optimistic; put back if the server says no
    this.paint( index );
    try {
      await Api.setExcluded( this.job.id , slide.n , next );
      this.recordExcluded( this.job.id , [ slide.n ] , next );
    } catch ( error ) {
      slide.excluded = !next;
      this.paint( index );
      this.say( I18n.format( "review.save_failed" , { error: error.message } ) , true );
    }
  },

  // A build step that is left out says why: it is an earlier stage of the
  // slide after it, which shows everything it does.
  badge( slide ) {
    return I18n.get( slide.build_step ? "review.build_badge" : "review.excluded_badge" );
  },

  paint( index ) {
    const slide = this.job.slides[ index ];
    if ( slide._tile ) {
      slide._tile.classList.toggle( "is-excluded" , slide.excluded );
      Dom.text( slide._tile.querySelector( ".tile-badge" ) , this.badge( slide ) );
    }
    this.renderCount();
    if ( Dom.get( "lightbox" ).open && index === this.index ) this.renderLarge();
  },

  // --- Crop ---------------------------------------------------------------

  frameAspect() {
    return ( this.job.frame_width || 16 ) / ( this.job.frame_height || 9 );
  },

  // What the grid shows: the crop being previewed, else the applied one.
  shownCrop() {
    return this.draft || this.job.crop || null;
  },

  previewCrop( box ) {
    this.draft = box;
    this.note = "";
    this.paintCrop();
  },

  paintCrop() {
    const box = this.shownCrop();
    const aspect = this.frameAspect();
    this.job.slides.forEach( function ( slide ) {
      if ( slide._frame ) Dom.cropTo( slide._frame , slide._image , box , aspect );
    } );
    const job = this.job;
    const drafting = this.draft !== null;
    let status = I18n.get( drafting ? "review.crop_draft" : job.crop ? "review.crop_on" : "review.crop_full" );
    if ( this.note ) status = this.note;
    Dom.text( Dom.get( "review-crop-status" ) , status );
    Dom.get( "review-crop-status" ).classList.toggle( "is-draft" , drafting );
    Dom.text( Dom.get( "review-crop-draw" ) , I18n.get( box ? "review.crop_adjust" : "review.crop_draw" ) );
    Dom.show( Dom.get( "review-crop-remove" ) , Boolean( job.crop ) && !drafting );
    Dom.show( Dom.get( "review-crop-apply" ) , drafting );
    Dom.show( Dom.get( "review-crop-cancel" ) , drafting );
    [ "review-crop-draw" , "review-crop-detect" , "review-crop-remove" , "review-crop-apply" , "review-crop-cancel" ]
      .forEach( function ( id ) { Dom.get( id ).disabled = Review.busy; } );
    this.renderCount();
  },

  // Draw on the first selected slide, or the first one still in the deck.
  drawCrop() {
    if ( Jobs.readOnly() ) return;
    const slides = this.job.slides;
    let start = this.selected.size ? Math.min.apply( null , Array.from( this.selected ) ) : -1;
    if ( start < 0 ) start = Math.max( 0 , slides.findIndex( function ( slide ) { return !slide.excluded; } ) );
    CropEditor.open( start , this.shownCrop() );
  },

  async detectCrop() {
    if ( Jobs.readOnly() ) return;
    this.busy = true;
    this.paintCrop();
    Dom.text( Dom.get( "review-crop-status" ) , I18n.get( "review.crop_detecting" ) );
    try {
      const found = await Api.detectCrop( this.job.id );
      if ( found.box ) this.previewCrop( found.box );
      else this.note = I18n.format( "review.crop_not_found" , { reason: found.reason } );
    } catch ( error ) {
      this.say( error.message , true );
    } finally {
      this.busy = false;
      this.paintCrop();
    }
  },

  // Cut every slide to `box` on the server, or back to full frames (null).
  async saveCrop( box ) {
    if ( Jobs.readOnly() ) return;
    const whole = box && box[ 0 ] <= 0.001 && box[ 1 ] <= 0.001 && box[ 2 ] >= 0.999 && box[ 3 ] >= 0.999;
    this.busy = true;
    this.paintCrop();
    Dom.text( Dom.get( "review-crop-status" ) , I18n.get( "review.crop_applying" ) );
    const jobId = this.job.id;
    const previous = this.job.crop || null;
    const next = whole ? null : box;
    try {
      this.showCrop( await Api.setCrop( jobId , next ) );
      const apply = async function ( value ) { Review.showCrop( await Api.setCrop( jobId , value ) ); };
      Undo.record( {
        label: I18n.get( "undo.crop" ),
        undo: function () { return apply( previous ); },
        redo: function () { return apply( next ); },
      } );
    } catch ( error ) {
      this.say( I18n.format( "review.save_failed" , { error: error.message } ) , true );
    } finally {
      this.busy = false;
      this.paintCrop();
    }
  },

  showCrop( job ) {
    if ( !this.job || this.job.id !== job.id ) return;
    this.job = job;
    this.draft = null;
    this.note = "";
    this.renderGrid();
    this.say( I18n.get( job.crop ? "review.saved_crop" : "review.saved_uncrop" ) );
    this.paintCrop();
  },

  // --- Full size ----------------------------------------------------------

  showLarge( index ) {
    this.index = index;
    this.renderLarge();
    const lightbox = Dom.get( "lightbox" );
    if ( !lightbox.open ) lightbox.showModal();
  },

  step( delta ) {
    const count = this.job.slides.length;
    this.index = ( this.index + delta + count ) % count;
    this.renderLarge();
  },

  renderLarge() {
    if ( Retime.active ) return;
    const slide = this.job.slides[ this.index ];
    const image = Dom.get( "lightbox-image" );
    image.src = Api.slideUrl( this.job , slide.n );
    image.classList.toggle( "is-excluded" , slide.excluded );
    Dom.text( Dom.get( "lightbox-caption" ) , this.caption( slide ) + ( slide.excluded ? " · " + this.badge( slide ) : "" ) );
    Dom.text( Dom.get( "lightbox-toggle" ) , I18n.get( slide.excluded ? "review.include_button" : "review.exclude_button" ) );
    // Moving a slide needs its video: on the server, or on YouTube.
    Dom.show( Dom.get( "lightbox-retime" ) , Boolean( this.job.retime ) );
    const source = Dom.get( "lightbox-source" );
    const at = Api.sourceUrl( this.job , slide.captured_sec );
    source.href = at || "#";
    Dom.show( source , Boolean( at ) );
  },

  // A slide now shows another frame: new image URLs everywhere it appears.
  showMoved( jobId , n , saved ) {
    if ( !this.job || this.job.id !== jobId ) return;
    const index = this.job.slides.findIndex( function ( slide ) { return slide.n === n; } );
    if ( index < 0 ) return;
    const slide = this.job.slides[ index ];
    slide.captured_sec = saved.captured_sec;
    slide.auto_captured_sec = saved.auto_captured_sec;
    slide.v = saved.v;
    if ( slide._image ) slide._image.src = Api.thumbUrl( this.job , n );
    if ( slide._tile ) Dom.text( slide._tile.querySelector( "figcaption .small" ) , this.caption( slide ) );
    if ( Dom.get( "lightbox" ).open && index === this.index ) this.renderLarge();
  },
};

// Re-timing one slide in the full-size view: the picture becomes a preview
// of the video at the chosen moment, stepped a frame or a second at a time
// (buttons, or the arrow keys with Shift for seconds) or dragged with a
// slider of frames around the slide's moment. "Use this frame" makes the
// slide that frame -- captured again at full resolution on the server --
// and Ctrl+Z moves it back. Times are whole frames: frame k is at k / fps.
const Retime = {
  active: false,
  index: 0,
  fps: 30,
  frame: 0,
  start_frame: 0,
  timer: null,
  saving: false,
  // Frames either side of the moment the slider covers.
  SPAN_SEC: 30,
  // How long a run of steps waits before asking for the frame.
  PREVIEW_DELAY_MS: 120,

  init() {
    Dom.all( "[data-retime-step]" ).forEach( function ( button ) {
      button.addEventListener( "click" , function () {
        Retime.moveBy( Math.round( Number( button.dataset.retimeStep ) * Retime.fps ) );
      } );
    } );
    Dom.all( "[data-retime-frames]" ).forEach( function ( button ) {
      button.addEventListener( "click" , function () { Retime.moveBy( Number( button.dataset.retimeFrames ) ); } );
    } );
    Dom.get( "retime-slider" ).addEventListener( "input" , function ( event ) {
      Retime.moveTo( Number( event.target.value ) , true );
    } );
    Dom.get( "retime-use" ).addEventListener( "click" , function () { Retime.save( false ); } );
    Dom.get( "retime-restore" ).addEventListener( "click" , function () { Retime.save( true ); } );
    Dom.get( "retime-cancel" ).addEventListener( "click" , function () { Retime.stop(); } );
    const image = Dom.get( "lightbox-image" );
    image.addEventListener( "load" , function () { image.classList.remove( "is-loading" ); } );
    image.addEventListener( "error" , function () {
      image.classList.remove( "is-loading" );
      if ( Retime.active ) Retime.status( I18n.get( "retime.preview_failed" ) , true );
    } );
  },

  // 1:02.345 -- the clock, to the millisecond.
  label( sec ) {
    const total = Math.max( 0 , Math.round( sec * 1000 ) );
    return I18n.clock( Math.floor( total / 1000 ) ) + "." + String( total % 1000 ).padStart( 3 , "0" );
  },

  start( index ) {
    if ( Jobs.readOnly() ) return;
    const job = Review.job;
    const slide = job.slides[ index ];
    if ( !slide || !job.retime ) return;
    this.active = true;
    this.index = index;
    this.fps = job.fps || 30;
    this.frame = Math.round( slide.captured_sec * this.fps );
    this.start_frame = this.frame;
    Dom.show( Dom.get( "lightbox-bar" ) , false );
    Dom.show( Dom.get( "retime-panel" ) , true );
    Dom.get( "lightbox-image" ).classList.remove( "is-excluded" );
    this.status( "" );
    this.centre();
    this.paint();
    this.preview();
    Dom.get( "retime-slider" ).focus();
  },

  stop() {
    if ( !this.active ) return;
    this.active = false;
    clearTimeout( this.timer );
    Dom.show( Dom.get( "retime-panel" ) , false );
    Dom.show( Dom.get( "lightbox-bar" ) , true );
    Dom.get( "lightbox-image" ).classList.remove( "is-loading" );
    if ( Dom.get( "lightbox" ).open ) Review.renderLarge();
  },

  lastFrame() {
    const duration = Review.job.duration_sec;
    return duration ? Math.floor( duration * this.fps ) : Infinity;
  },

  // The slider spans SPAN_SEC either side of the frame; stepping past its
  // end moves the span along.
  centre() {
    const slider = Dom.get( "retime-slider" );
    const span = Math.round( this.SPAN_SEC * this.fps );
    slider.min = String( Math.max( 0 , this.frame - span ) );
    slider.max = String( Math.min( this.lastFrame() , this.frame + span ) );
    slider.value = String( this.frame );
  },

  moveBy( frames ) { this.moveTo( this.frame + frames , false ); },

  moveTo( frame , fromSlider ) {
    const next = Math.max( 0 , Math.min( this.lastFrame() , Math.round( frame ) ) );
    if ( next === this.frame ) return;
    this.frame = next;
    const slider = Dom.get( "retime-slider" );
    if ( !fromSlider ) {
      if ( next < Number( slider.min ) || next > Number( slider.max ) ) this.centre();
      else slider.value = String( next );
    }
    this.status( "" );
    this.paint();
    clearTimeout( this.timer );
    this.timer = setTimeout( function () { Retime.preview(); } , this.PREVIEW_DELAY_MS );
  },

  sec() { return this.frame / this.fps; },

  paint() {
    const slide = Review.job.slides[ this.index ];
    const offset = this.frame - this.start_frame;
    Dom.text( Dom.get( "retime-time" ) , I18n.format( "retime.time" , {
      time: this.label( this.sec() ),
      frame: this.frame,
      offset: ( offset > 0 ? "+" : offset < 0 ? "−" : "±" ) + Math.abs( offset ),
    } ) );
    Dom.get( "retime-use" ).disabled = this.saving || offset === 0;
    Dom.show( Dom.get( "retime-restore" ) , Review.moved( slide ) );
    Dom.get( "retime-restore" ).disabled = this.saving;
  },

  // Changing src drops the load still running for the frame before.
  preview() {
    const image = Dom.get( "lightbox-image" );
    image.classList.add( "is-loading" );
    image.src = Api.peekUrl( Review.job , this.sec() );
  },

  status( message , failed ) {
    const line = Dom.get( "retime-status" );
    Dom.text( line , message );
    line.classList.toggle( "text-danger" , Boolean( failed ) );
  },

  key( event ) {
    const second = Math.round( this.fps );
    if ( event.key === "ArrowLeft" || event.key === "," ) {
      event.preventDefault();
      this.moveBy( event.shiftKey ? -second : -1 );
    } else if ( event.key === "ArrowRight" || event.key === "." ) {
      event.preventDefault();
      this.moveBy( event.shiftKey ? second : 1 );
    } else if ( event.key === "Enter" && !event.target.closest( "button, a" ) ) {
      event.preventDefault();
      this.save( false );
    }
  },

  // Keep the frame shown, or (restore) go back to the one detected.
  async save( restore ) {
    if ( this.saving ) return;
    const job = Review.job;
    const slide = job.slides[ this.index ];
    if ( !restore && this.frame === this.start_frame ) return;
    const jobId = job.id;
    const n = slide.n;
    // Ctrl+Z puts back the moment the slide had: the detected one is
    // restored from its saved capture, any other is captured again.
    const before = Review.moved( slide ) ? slide.captured_sec : null;
    const after = restore ? null : this.sec();
    this.saving = true;
    this.paint();
    this.status( I18n.get( "retime.saving" ) );
    try {
      const saved = await Api.setSlideTime( jobId , n , after );
      this.saving = false;
      this.stop();
      Review.showMoved( jobId , n , saved );
      Review.say( I18n.format( restore ? "retime.saved_restore" : "retime.saved" , {
        n: n , time: this.label( saved.captured_sec ) } ) );
      const apply = async function ( value ) { Review.showMoved( jobId , n , await Api.setSlideTime( jobId , n , value ) ); };
      Undo.record( {
        label: I18n.get( "undo.slide_time" ),
        undo: function () { return apply( before ); },
        redo: function () { return apply( after ); },
      } );
    } catch ( error ) {
      this.saving = false;
      this.paint();
      this.status( I18n.format( "review.save_failed" , { error: error.message } ) , true );
    }
  },
};

// Drawing the crop on a whole frame. The rectangle is in fractions of the
// frame and stays put while stepping through the slides, so it can be
// checked against all of them; "Preview on all slides" hands it back to the
// review grid, still unapplied.
const CropEditor = {
  index: 0,
  box: null,
  drag: null,
  // Smaller than this (a click rather than a drag) draws nothing.
  minSide: 0.02,

  init() {
    const dialog = Dom.get( "crop-editor" );
    const stage = Dom.get( "crop-stage" );
    Dom.get( "crop-close" ).addEventListener( "click" , function () { dialog.close(); } );
    Dom.get( "crop-prev" ).addEventListener( "click" , function () { CropEditor.step( -1 ); } );
    Dom.get( "crop-next" ).addEventListener( "click" , function () { CropEditor.step( 1 ); } );
    Dom.get( "crop-reset" ).addEventListener( "click" , function () {
      CropEditor.box = [ 0 , 0 , 1 , 1 ];
      CropEditor.paint();
    } );
    Dom.get( "crop-done" ).addEventListener( "click" , function () {
      const box = CropEditor.box;
      dialog.close();
      if ( box ) Review.previewCrop( box.map( function ( value ) { return Math.round( value * 10000 ) / 10000; } ) );
    } );
    dialog.addEventListener( "keydown" , function ( event ) {
      if ( event.key === "ArrowLeft" ) { event.preventDefault(); CropEditor.step( -1 ); }
      if ( event.key === "ArrowRight" ) { event.preventDefault(); CropEditor.step( 1 ); }
    } );
    stage.addEventListener( "pointerdown" , function ( event ) { CropEditor.down( event ); } );
    stage.addEventListener( "pointermove" , function ( event ) { CropEditor.move( event ); } );
    stage.addEventListener( "pointerup" , function ( event ) { CropEditor.up( event ); } );
    stage.addEventListener( "pointercancel" , function ( event ) { CropEditor.up( event ); } );
  },

  open( index , box ) {
    this.index = index;
    this.box = box ? box.slice() : null;
    this.render();
    const dialog = Dom.get( "crop-editor" );
    if ( !dialog.open ) dialog.showModal();
  },

  step( delta ) {
    const count = Review.job.slides.length;
    this.index = ( this.index + delta + count ) % count;
    this.render();
  },

  render() {
    const slide = Review.job.slides[ this.index ];
    Dom.get( "crop-image" ).src = Api.frameUrl( Review.job , slide.n );
    Dom.text( Dom.get( "crop-caption" ) , Review.caption( slide ) );
    this.paint();
  },

  paint() {
    const rect = Dom.get( "crop-rect" );
    const box = this.box;
    Dom.show( rect , Boolean( box ) );
    Dom.get( "crop-done" ).disabled = !box;
    if ( !box ) {
      Dom.text( Dom.get( "crop-size" ) , "" );
      return;
    }
    rect.style.left = ( box[ 0 ] * 100 ) + "%";
    rect.style.top = ( box[ 1 ] * 100 ) + "%";
    rect.style.width = ( ( box[ 2 ] - box[ 0 ] ) * 100 ) + "%";
    rect.style.height = ( ( box[ 3 ] - box[ 1 ] ) * 100 ) + "%";
    Dom.text( Dom.get( "crop-size" ) , I18n.format( "review.crop_size" , {
      width: Math.round( ( box[ 2 ] - box[ 0 ] ) * ( Review.job.frame_width || 0 ) ),
      height: Math.round( ( box[ 3 ] - box[ 1 ] ) * ( Review.job.frame_height || 0 ) ),
    } ) );
  },

  // Where the pointer is, in fractions of the picture, kept inside it.
  point( event ) {
    const area = Dom.get( "crop-image" ).getBoundingClientRect();
    const clamp = function ( value ) { return Math.min( 1 , Math.max( 0 , value ) ); };
    return [ clamp( ( event.clientX - area.left ) / area.width ) , clamp( ( event.clientY - area.top ) / area.height ) ];
  },

  down( event ) {
    if ( event.button !== 0 ) return;
    const at = this.point( event );
    const handle = event.target.dataset ? event.target.dataset.handle : undefined;
    const before = this.box;
    let mode;
    if ( handle && this.box ) {
      mode = handle;
    } else if ( event.target === Dom.get( "crop-rect" ) && this.box ) {
      mode = "move";
    } else {
      // A new rectangle, from here to wherever the drag ends.
      mode = "se";
      this.box = [ at[ 0 ] , at[ 1 ] , at[ 0 ] , at[ 1 ] ];
    }
    this.drag = { mode: mode , start: at , box: this.box.slice() , before: before };
    Dom.get( "crop-stage" ).setPointerCapture( event.pointerId );
    event.preventDefault();
    this.paint();
  },

  move( event ) {
    const drag = this.drag;
    if ( !drag ) return;
    const at = this.point( event );
    const b = drag.box.slice();
    if ( drag.mode === "move" ) {
      // Shift the whole rectangle, but never past the picture's edges.
      const dx = Math.min( Math.max( at[ 0 ] - drag.start[ 0 ] , -b[ 0 ] ) , 1 - b[ 2 ] );
      const dy = Math.min( Math.max( at[ 1 ] - drag.start[ 1 ] , -b[ 1 ] ) , 1 - b[ 3 ] );
      this.box = [ b[ 0 ] + dx , b[ 1 ] + dy , b[ 2 ] + dx , b[ 3 ] + dy ];
    } else {
      if ( drag.mode.includes( "w" ) ) b[ 0 ] = at[ 0 ];
      if ( drag.mode.includes( "e" ) ) b[ 2 ] = at[ 0 ];
      if ( drag.mode.includes( "n" ) ) b[ 1 ] = at[ 1 ];
      if ( drag.mode.includes( "s" ) ) b[ 3 ] = at[ 1 ];
      // Dragging an edge past the opposite one flips the rectangle.
      this.box = [ Math.min( b[ 0 ] , b[ 2 ] ) , Math.min( b[ 1 ] , b[ 3 ] ) , Math.max( b[ 0 ] , b[ 2 ] ) , Math.max( b[ 1 ] , b[ 3 ] ) ];
    }
    this.paint();
  },

  up() {
    if ( !this.drag ) return;
    const box = this.box;
    // A click rather than a drag (or a rectangle squashed flat) keeps what
    // was there before.
    if ( box && ( box[ 2 ] - box[ 0 ] < this.minSide || box[ 3 ] - box[ 1 ] < this.minSide ) ) this.box = this.drag.before;
    this.drag = null;
    this.paint();
  },
};

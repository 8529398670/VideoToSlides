// Review: every slide a job extracted, as a grid.
//
// Picking slides works like a file manager: click selects one, Shift-click
// a range from the last slide clicked, Ctrl-click (Cmd on a Mac) adds or
// removes one, Ctrl-A selects all. "Leave out" / "Include" -- or X -- then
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
// Exclusions and the crop are saved on the server, so closing this and
// exporting later still honours them.
const Review = {
  job: null,
  index: 0,
  selected: new Set(),
  anchor: null,
  // A crop being previewed, not applied yet: [x0, y0, x1, y1].
  draft: null,
  busy: false,
  note: "",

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
    lightbox.addEventListener( "keydown" , function ( event ) {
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
      if ( event.target === lightbox ) lightbox.close();
    } );

    CropEditor.init();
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
    const level = ( job.detect && job.detect.level ) || "default";
    Dom.text( Dom.get( "review-detect-status" ) , I18n.format( "review.detect_status" , {
      level: I18n.get( "find_more.level_" + level ) } ) );
    Dom.show( Dom.get( "review-find-more" ) , Boolean( job.can_rerun ) );
    this.renderGrid();
    this.renderCount();
    const dialog = Dom.get( "review-dialog" );
    if ( !dialog.open ) dialog.showModal();
  },

  renderCount() {
    const job = this.job;
    const included = job.slides.filter( function ( slide ) { return !slide.excluded; } ).length;
    job.included_count = included;
    Dom.text( Dom.get( "review-count" ) , I18n.format( "review.count" , { included: included , total: job.slides.length } ) );
    Dom.get( "review-convert" ).disabled = included === 0 || this.busy;
  },

  caption( slide ) {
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
    const adding = event.ctrlKey || event.metaKey;
    if ( event.shiftKey && this.anchor !== null ) {
      if ( !adding ) this.selected.clear();
      const from = Math.min( this.anchor , index );
      const to = Math.max( this.anchor , index );
      for ( let i = from ; i <= to ; i += 1 ) this.selected.add( i );
    } else if ( adding ) {
      if ( this.selected.has( index ) ) this.selected.delete( index );
      else this.selected.add( index );
      this.anchor = index;
    } else {
      this.selected = new Set( [ index ] );
      this.anchor = index;
    }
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

  // The deck becomes exactly the selection.
  async keepOnlySelected() {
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
    const slides = this.job.slides;
    let start = this.selected.size ? Math.min.apply( null , Array.from( this.selected ) ) : -1;
    if ( start < 0 ) start = Math.max( 0 , slides.findIndex( function ( slide ) { return !slide.excluded; } ) );
    CropEditor.open( start , this.shownCrop() );
  },

  async detectCrop() {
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
    const slide = this.job.slides[ this.index ];
    const image = Dom.get( "lightbox-image" );
    image.src = Api.slideUrl( this.job , slide.n );
    image.classList.toggle( "is-excluded" , slide.excluded );
    Dom.text( Dom.get( "lightbox-caption" ) , this.caption( slide ) + ( slide.excluded ? " · " + this.badge( slide ) : "" ) );
    Dom.text( Dom.get( "lightbox-toggle" ) , I18n.get( slide.excluded ? "review.include_button" : "review.exclude_button" ) );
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

// YouTube cookies: those of a signed-in youtube.com session, so this
// account's YouTube downloads run signed in (fewer "confirm you're not a
// bot" refusals; age-restricted and members-only videos work).
//
// Three ways in: a cookies.txt file (picked or dropped) and pasted text (a
// cookies.txt, a JSON export or a Cookie header), which work everywhere,
// and -- for the owner, on a server running on their own computer --
// reading them straight from a browser there. The server never
// sends the cookies back; this screen only ever sees how many there are and
// when they expire.
const YoutubeSignIn = {
  me: null,
  status: null,

  async init( me ) {
    this.me = me;
    const enabled = Boolean( me.features && me.features.youtube );
    Dom.show( Dom.get( "nav-youtube-sign-in" ) , enabled );
    if ( !enabled ) return;
    Dom.show( Dom.get( "youtube-sign-in-panel" ) , true );
    Dom.get( "yt-cookies-file" ).addEventListener( "change" , function ( event ) {
      const file = event.target.files && event.target.files[ 0 ];
      event.target.value = "";
      if ( file ) YoutubeSignIn.upload( file );
    } );
    const drop = Dom.get( "yt-cookies-drop" );
    drop.addEventListener( "dragover" , function ( event ) {
      event.preventDefault();
      drop.classList.add( "is-over" );
    } );
    drop.addEventListener( "dragleave" , function () { drop.classList.remove( "is-over" ); } );
    drop.addEventListener( "drop" , function ( event ) {
      event.preventDefault();
      drop.classList.remove( "is-over" );
      const file = event.dataTransfer && event.dataTransfer.files[ 0 ];
      if ( file ) YoutubeSignIn.upload( file );
    } );
    const pasted = Dom.get( "yt-cookies-text" );
    const pasteSave = Dom.get( "yt-cookies-paste-save" );
    pasted.addEventListener( "input" , function () { pasteSave.disabled = pasted.value.trim() === ""; } );
    pasteSave.addEventListener( "click" , this.savePasted.bind( this ) );
    Dom.get( "yt-cookies-remove" ).addEventListener( "click" , this.remove.bind( this ) );
    Dom.get( "yt-cookies-import-go" ).addEventListener( "click" , this.importFromBrowser.bind( this ) );
    await this.refresh();
  },

  say( message , ok ) {
    const box = Dom.get( "yt-cookies-result" );
    box.className = message ? "alert " + ( ok ? "alert-success" : "alert-danger" ) : "";
    Dom.text( box , message || "" );
    Dom.show( box , Boolean( message ) );
  },

  async refresh() {
    try {
      this.render( await Api.youtubeCookies() );
    } catch ( error ) {
      App.showError( error.message );
    }
  },

  day( iso ) {
    return new Date( iso ).toLocaleDateString( undefined , { dateStyle: "medium" } );
  },

  render( status ) {
    this.status = status;
    const saved = status.saved;
    let text = I18n.get( "youtube_sign_in.not_saved" );
    if ( saved ) {
      const source = saved.source.indexOf( "browser:" ) === 0
        ? I18n.format( "youtube_sign_in.source_browser" , { browser: saved.source.slice( 8 ) } )
        : I18n.get( "youtube_sign_in.source_upload" );
      text = I18n.format( saved.expires_at ? "youtube_sign_in.saved" : "youtube_sign_in.saved_no_expiry" , {
        count: saved.count,
        source: source,
        saved: this.day( saved.saved_at ),
        expires: saved.expires_at ? this.day( saved.expires_at ) : "",
      } );
    }
    Dom.text( Dom.get( "yt-cookies-status" ) , text );
    Dom.show( Dom.get( "yt-cookies-stale" ) , Boolean( saved && saved.stale ) );
    Dom.show( Dom.get( "yt-cookies-remove" ) , Boolean( saved ) );
    Dom.text( Dom.get( "yt-cookies-upload-label" ).firstElementChild ,
      I18n.get( saved ? "youtube_sign_in.replace_button" : "youtube_sign_in.upload_button" ) );
    const select = Dom.get( "yt-cookies-browser" );
    if ( select.options.length === 0 ) {
      ( status.browsers || [] ).forEach( function ( browser ) {
        select.appendChild( Dom.el( "option" , { text: I18n.get( "youtube_sign_in.browser_" + browser ) || browser , attrs: { value: browser } } ) );
      } );
    }
    Dom.show( Dom.get( "yt-cookies-import" ) , Boolean( status.can_import ) );
  },

  async upload( file ) {
    if ( file.size > 256 * 1024 ) {
      this.say( I18n.get( "youtube_sign_in.too_big" ) , false );
      return;
    }
    let text;
    try {
      text = await file.text();
    } catch ( error ) {
      this.say( error.message , false );
      return;
    }
    try {
      this.render( await Api.saveYoutubeCookies( text ) );
      this.say( I18n.get( "youtube_sign_in.saved_notice" ) , true );
    } catch ( error ) {
      this.say( error.message , false );
    }
  },

  async savePasted() {
    const pasted = Dom.get( "yt-cookies-text" );
    const button = Dom.get( "yt-cookies-paste-save" );
    if ( new Blob( [ pasted.value ] ).size > 256 * 1024 ) {
      this.say( I18n.get( "youtube_sign_in.too_big" ) , false );
      return;
    }
    button.disabled = true;
    try {
      this.render( await Api.saveYoutubeCookies( pasted.value ) );
      // The cookies are a credential: once saved, they leave the page.
      pasted.value = "";
      this.say( I18n.get( "youtube_sign_in.saved_notice" ) , true );
    } catch ( error ) {
      this.say( error.message , false );
      button.disabled = false;
    }
  },

  async importFromBrowser() {
    const browser = Dom.get( "yt-cookies-browser" ).value;
    const button = Dom.get( "yt-cookies-import-go" );
    button.disabled = true;
    this.say( I18n.get( "youtube_sign_in.importing" ) , true );
    try {
      this.render( await Api.importYoutubeCookies( browser ) );
      this.say( I18n.get( "youtube_sign_in.saved_notice" ) , true );
    } catch ( error ) {
      this.say( error.message , false );
    }
    button.disabled = false;
  },

  async remove() {
    const question = I18n.get( "youtube_sign_in.remove_confirm" );
    if ( question !== "" && !window.confirm( question ) ) return;
    try {
      this.render( await Api.deleteYoutubeCookies() );
      this.say( "" );
    } catch ( error ) {
      this.say( error.message , false );
    }
  },
};

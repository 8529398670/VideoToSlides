// Every call to the server goes through here, so the things that are easy to
// forget -- sending the cookie, attaching the CSRF token, turning a non-2xx
// response into a real Error -- happen once instead of at each call site.
const Api = {
  csrfToken: null,

  async request( path , options ) {
    const settings = options || {};
    let response;
    try {
      response = await fetch( path , {
        method: settings.method || "GET",
        // The session cookie is the only credential; without this an
        // authenticated request silently arrives as an anonymous one.
        credentials: "same-origin",
        headers: settings.headers || { "Content-Type": "application/json" },
        body: settings.raw || ( settings.body ? JSON.stringify( settings.body ) : undefined ),
      } );
    } catch ( networkError ) {
      // Never reached the server, so only the browser can log it. Its own
      // words for this ("Failed to fetch") mean nothing to anyone reading them.
      Track.failed( path , 0 );
      throw new Error( I18n.get( "errors.network" ) || networkError.message );
    }

    // Which build answered: a page left open across a deploy hears about it
    // here (fresh.js). Not every page loads fresh.js.
    if ( typeof Fresh !== "undefined" ) Fresh.heard( response.headers.get( "X-App-Version" ) );

    let payload = {};
    try {
      payload = await response.json();
    } catch ( parseError ) {
      payload = {};
    }

    if ( !response.ok ) {
      if ( response.status >= 500 ) Track.failed( path , response.status );
      // 401 only ever means "no session": a wrong password is a 400 and a
      // wrong code a 403. Api.me() reports it instead, for the page to decide.
      if ( response.status === 401 && path !== "/api/me" && App.currentUser ) this.sessionEnded();
      const error = new Error( this.failureText( payload , response ) );
      error.status = response.status;
      // The whole body, for callers that need more than the code (the
      // Settings screen's problems list, a 409's current version).
      error.payload = payload;
      throw error;
    }
    return payload;
  },

  // The session is gone (it expired, or was signed out from another device), so
  // nothing on this page can work. Say so, rather than leaving every button to
  // fail one at a time.
  sessionEnded() {
    window.location.replace( "/signed-out/ended" );
  },

  // A failure on the server's side comes with a reference, which is the one
  // thing that lets whoever reads it out be matched to a line in the log.
  failureText( payload , response ) {
    const text = payload.error || response.statusText;
    if ( !payload.request_id ) return text;
    const worded = I18n.get( "errors.reference" );
    return worded ? worded.replace( "{reference}" , payload.request_id ) : text;
  },

  // Any state-changing call carries the per-session CSRF token in the body.
  // Wrapping it here means a new endpoint cannot forget it.
  async post( path , body ) {
    return this.request( path , {
      method: "POST",
      body: Object.assign( {} , body || {} , { csrf_token: this.csrfToken } ),
    } );
  },

  async me() {
    try {
      const payload = await this.request( "/api/me" );
      this.csrfToken = payload.csrf_token;
      return payload;
    } catch ( error ) {
      if ( error.status === 401 ) return { authenticated: false };
      throw error;
    }
  },

  // The one POST with no CSRF token: there is no session yet to hold one.
  // The server guards it by requiring this JSON body instead -- see the
  // login route on the server side.
  login( credential ) {
    return this.request( "/api/login" , { method: "POST" , body: { credential: credential } } );
  },

  // Signing in by password, and giving the code an account with two-factor
  // on is asked for. No session yet, so the same rule as login().
  finishSignIn( challenge , code ) {
    return this.request( "/api/login/two-factor" , { method: "POST" , body: { challenge: challenge , code: code } } );
  },

  // Invite links: no session yet either, so the same JSON-body rule as
  // login() applies. The credential always goes in the body.
  joinInfo( credential )                { return this.request( "/api/join/info" , { method: "POST" , body: { credential: credential } } ); },
  joinMatch( credential , name )        { return this.request( "/api/join/match" , { method: "POST" , body: { credential: credential , display_name: name } } ); },
  joinCreate( credential , name )       { return this.request( "/api/join/create" , { method: "POST" , body: { credential: credential , display_name: name } } ); },
  joinClaim( credential , userId , pin ) {
    return this.request( "/api/join/claim" , { method: "POST" , body: { credential: credential , user_id: userId , pin: pin || "" } } );
  },

  // expect is the name the caller believes is stored. The server refuses
  // with a 409 when it is not, so an undo never overwrites a rename made
  // somewhere else in the meantime.
  rename( displayName , expect ) {
    const body = { display_name: displayName };
    if ( expect !== undefined ) body.expect = expect;
    return this.post( "/api/account/rename" , body );
  },
  setPin( pin )                { return this.post( "/api/account/pin" , { pin: pin } ); },
  // The whole set of changed keys; {} puts them all back. See shortcuts.js.
  setShortcuts( shortcuts )    { return this.post( "/api/account/shortcuts" , { shortcuts: shortcuts } ); },
  // Your whole list of themes (null: back to the defaults), the built-in
  // themes it has seen and the one you use; or only the one you use. See theme.js.
  setThemes( themes , id , builtins ) { return this.post( "/api/account/themes" , { themes: themes , theme_id: id , builtins: builtins || 0 } ); },
  setTheme( id )               { return this.post( "/api/account/theme" , { theme_id: id } ); },
  // The themes everyone without their own list sees; null is the built-in ones.
  themeDefaults()              { return this.request( "/api/admin/theme-defaults" ); },
  setThemeDefaults( themes , builtins ) { return this.post( "/api/admin/theme-defaults" , { themes: themes , builtins: builtins || 0 } ); },
  startTwoFactor()             { return this.post( "/api/account/two-factor/start" ); },
  confirmTwoFactor( code )     { return this.post( "/api/account/two-factor/confirm" , { code: code } ); },
  disableTwoFactor( code )     { return this.post( "/api/account/two-factor/disable" , { code: code } ); },
  // options is LoginLinks.body: how often and how long the link works.
  createMyLoginLink( options ) { return this.post( "/api/account/login-link" , options ); },
  cancelMyLoginLink()          { return this.post( "/api/account/login-link/cancel" ); },
  logout()                     { return this.post( "/api/logout" ); },
  // The one POST with no CSRF token, like login: opening a view link spends it.
  openView( credential ) {
    return this.request( "/api/view" , { method: "POST" , body: { credential: credential } } );
  },
  // View links: this account shown read-only to whoever holds the link.
  // options is ViewLinks.body: label, uses and expiry, with defaults left out.
  viewLinks()                  { return this.request( "/api/account/view-links" ); },
  createViewLink( options )    { return this.post( "/api/account/view-links" , options ); },
  revokeViewLink( linkId )     { return this.post( "/api/account/view-links/" + encodeURIComponent( linkId ) + "/revoke" ); },
  userViewLinks( userId )      { return this.request( "/api/admin/users/" + userId + "/view-links" ); },
  createUserViewLink( userId , options ) { return this.post( "/api/admin/users/" + userId + "/view-links" , options ); },
  revokeUserViewLink( userId , linkId ) {
    return this.post( "/api/admin/users/" + userId + "/view-links/" + encodeURIComponent( linkId ) + "/revoke" );
  },
  // Mirrors (admin only): one account's data kept copied into another's.
  mirrors( userId )            { return this.request( "/api/admin/mirrors" + this.query( { user_id: userId } ) ); },
  createMirror( fromUserId , toUserId , twoWay , onNameClash ) {
    return this.post( "/api/admin/mirrors" , { from_user_id: fromUserId , to_user_id: toUserId , two_way: twoWay , on_name_clash: onNameClash } );
  },
  syncMirror( mirrorId )       { return this.post( "/api/admin/mirrors/" + encodeURIComponent( mirrorId ) + "/sync" ); },
  deleteMirror( mirrorId , removeCopies ) {
    return this.post( "/api/admin/mirrors/" + encodeURIComponent( mirrorId ) + "/delete" , { remove_copies: removeCopies } );
  },
  listTeam( offset )           { return this.request( "/api/team" + this.query( { offset: offset } ) ); },
  // params is what Pager.params answers: the table's sort and search, or nothing.
  listUsers( offset , params ) { return this.request( "/api/admin/users" + this.query( { offset: offset , ...params } ) ); },
  userSessions( userId , offset ) { return this.request( "/api/admin/users/" + userId + "/sessions" + this.query( { offset: offset } ) ); },
  revokeUserSession( userId , sessionId ) {
    return this.post( "/api/admin/users/" + userId + "/sessions/" + encodeURIComponent( sessionId ) + "/revoke" );
  },
  createUser( name , role , options ) { return this.post( "/api/admin/users" , Object.assign( { display_name: name , role: role } , options ) ); },
  renameUser( userId , name , expect ) { return this.post( "/api/admin/users/" + userId + "/rename" , { display_name: name , expect: expect } ); },
  setUserRole( userId , role ) { return this.post( "/api/admin/users/" + userId + "/role" , { role: role } ); },
  setUserExpiry( userId , expiresAt ) { return this.post( "/api/admin/users/" + userId + "/expiry" , { expires_at: expiresAt } ); },
  reissueLogin( userId , options ) { return this.post( "/api/admin/users/" + userId + "/reissue-login" , options ); },
  cancelLoginLink( userId )    { return this.post( "/api/admin/users/" + userId + "/cancel-login-link" ); },
  setDisabled( userId , flag ) { return this.post( "/api/admin/users/" + userId + "/disabled" , { disabled: flag } ); },
  revokeAccess( userId )       { return this.post( "/api/admin/users/" + userId + "/revoke-access" ); },
  deleteUser( userId )         { return this.post( "/api/admin/users/" + userId + "/delete" ); },
  resetTwoFactor( userId )     { return this.post( "/api/admin/users/" + userId + "/reset-two-factor" ); },
  listInvites( offset , params ) { return this.request( "/api/admin/invite-links" + this.query( { offset: offset , ...params } ) ); },
  createInvite( label , maxUses , days , role ) {
    return this.post( "/api/admin/invite-links" , { label: label , max_uses: maxUses , days: days , role: role || "user" } );
  },
  renameInvite( linkId , label , expect ) {
    return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/rename" , { label: label , expect: expect } );
  },
  // days left out keeps the expiry.
  setInviteLimits( linkId , maxUses , days ) {
    return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/limits" , days === null ? { max_uses: maxUses } : { max_uses: maxUses , days: days } );
  },
  switchOnInvite( linkId )     { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/switch-on" ); },
  revokeInvite( linkId )       { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/revoke" ); },
  deleteInvite( linkId )       { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/delete" ); },
  restoreInvite( linkId )      { return this.post( "/api/admin/invite-links/" + encodeURIComponent( linkId ) + "/restore" ); },

  // API keys. createKey's expiresInDays is passed through as-is including null,
  // because the server reads absent as "use the default" and 0 as "never
  // expires" -- collapsing them here would lose the distinction.
  listKeys( offset , params )  { return this.request( "/api/keys" + this.query( { offset: offset , ...params } ) ); },
  createKey( name , role , expiresInDays ) {
    return this.post( "/api/keys" , { name: name , role: role , expires_in_days: expiresInDays } );
  },
  // expect is the name it is replacing: see Undo in the frontend reference.
  renameKey( keyId , name , expect ) {
    return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/rename" , { name: name , expect: expect } );
  },
  setKeyExpiry( keyId , days ) {
    return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/expiry" , { expires_in_days: days } );
  },
  // Whether one of your own keys may make a login link for your account.
  setKeySignIn( keyId , on ) {
    return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/sign-in" , { may_sign_in: on } );
  },
  // Whether one of the owner's own admin keys may mint keys for other
  // accounts (an outside admin tool such as ProjectPortal). Owner only.
  setKeyMintKeys( keyId , on ) {
    return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/mint-keys" , { may_mint_keys: on } );
  },
  revokeKey( keyId )           { return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/revoke" ); },
  deleteKey( keyId )           { return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/delete" ); },
  restoreKey( keyId )          { return this.post( "/api/keys/" + encodeURIComponent( keyId ) + "/restore" ); },
  listAllKeys( offset , params ) { return this.request( "/api/admin/keys" + this.query( { offset: offset , ...params } ) ); },
  createKeyFor( userId , name , role , expiresInDays ) {
    return this.post( "/api/admin/keys" , { user_id: userId , name: name , role: role , expires_in_days: expiresInDays } );
  },
  renameAnyKey( keyId , name , expect ) {
    return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/rename" , { name: name , expect: expect } );
  },
  setAnyKeyExpiry( keyId , days ) {
    return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/expiry" , { expires_in_days: days } );
  },
  revokeAnyKey( keyId )        { return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/revoke" ); },
  deleteAnyKey( keyId )        { return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/delete" ); },
  restoreAnyKey( keyId )       { return this.post( "/api/admin/keys/" + encodeURIComponent( keyId ) + "/restore" ); },

  // The owner's Instances screen (spec 14-instances.md): the control
  // session's alone, a 404 to anyone else.
  instances()                  { return this.request( "/api/owner/instances" ); },
  ownerStorage()               { return this.request( "/api/owner/storage" ); },
  createInstance( name , adminName ) {
    return this.post( "/api/owner/instances" , adminName ? { name: name , admin_name: adminName } : { name: name } );
  },
  instancePath( iid , verb )   { return "/api/owner/instances/" + encodeURIComponent( iid ) + "/" + verb; },
  renameInstance( iid , name ) { return this.post( this.instancePath( iid , "rename" ) , { name: name } ); },
  setInstanceLimits( iid , limits ) { return this.post( this.instancePath( iid , "limits" ) , limits ); },
  setInstanceOverrides( iid , overrides ) { return this.post( this.instancePath( iid , "auth-overrides" ) , overrides ); },
  instanceAccounts( iid )      { return this.request( this.instancePath( iid , "accounts" ) ); },
  setInstanceAdmin( iid , userId , on ) { return this.post( this.instancePath( iid , "admins" ) , { user_id: userId , on: on } ); },
  archiveInstance( iid )       { return this.post( this.instancePath( iid , "archive" ) ); },
  restoreInstance( iid )       { return this.post( this.instancePath( iid , "restore" ) ); },
  enterInstance( iid )         { return this.post( this.instancePath( iid , "enter" ) ); },
  backToControl()              { return this.post( "/api/owner/control" ); },
  endLegacyCredentials()       { return this.post( "/api/owner/instances/legacy-credentials/end" ); },
  // The export is a file, not JSON: a refusal still is.
  async exportInstance( iid , includeKey ) {
    const response = await fetch( this.instancePath( iid , "export" ) , {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify( { include_key: includeKey , csrf_token: this.csrfToken } ),
    } );
    if ( !response.ok ) {
      let payload = {};
      try {
        payload = await response.json();
      } catch ( parseError ) { /* no body to read */ }
      const error = new Error( this.failureText( payload , response ) );
      error.status = response.status;
      throw error;
    }
    return response.blob();
  },

  // The one stream a page keeps open to hear what changed (changes.js).
  changesPath( topics )        { return "/api/changes" + this.query( { topics: topics } ); },

  // The activity log (owner only; the server answers anyone else with 404).
  // q is the search box as typed; the server parses it.
  logDays( query ) {
    return this.request( "/api/owner/logs/days" + this.query( { q: query } ) );
  },
  logDay( date , query , before ) {
    return this.request( "/api/owner/logs/days/" + encodeURIComponent( date ) + this.query( { q: query , before: before } ) );
  },
  logStreamPath()              { return "/api/owner/logs/stream"; },
  logDownloadPath( date )      { return "/api/owner/logs/days/" + encodeURIComponent( date ) + "/download"; },
  deleteLogDay( date )         { return this.post( "/api/owner/logs/days/" + encodeURIComponent( date ) + "/delete" ); },
  pruneLogs()                  { return this.post( "/api/owner/logs/prune" ); },
  ipNames()                    { return this.request( "/api/owner/logs/ip-names" ); },
  setIpName( target , name )   { return this.post( "/api/owner/logs/ip-names" , { target: target , name: name } ); },
  deleteIpName( target )       { return this.post( "/api/owner/logs/ip-names/delete" , { target: target } ); },

  // Where this account is signed in.
  sessions( offset )           { return this.request( "/api/account/sessions" + this.query( { offset: offset } ) ); },
  labelSession( sessionId , label , expect ) {
    return this.post( "/api/account/sessions/" + encodeURIComponent( sessionId ) + "/label" , { label: label , expect: expect } );
  },
  revokeSession( sessionId )   { return this.post( "/api/account/sessions/" + encodeURIComponent( sessionId ) + "/revoke" ); },
  revokeOtherSessions()        { return this.post( "/api/account/sessions/revoke-others" ); },

  // config.yaml as the Settings screen (owner only). version is the one
  // settings() returned; the server refuses a save against any other.
  settings()                   { return this.request( "/api/owner/settings" ); },
  saveSettings( version , changes ) {
    return this.post( "/api/owner/settings" , { version: version , changes: changes } );
  },

  // "?a=1&b=2" from the fields that have a value, or "" when none do.
  query( fields ) {
    const params = new URLSearchParams();
    Object.entries( fields ).forEach( function ( entry ) {
      if ( entry[ 1 ] !== undefined && entry[ 1 ] !== null && entry[ 1 ] !== "" ) params.set( entry[ 0 ] , String( entry[ 1 ] ) );
    } );
    const text = params.toString();
    return text ? "?" + text : "";
  },

  // ---- This app's own calls: videos, jobs, decks, Google. ----
  // Uploads. A chunk is raw bytes rather than JSON, so the CSRF token rides
  // in a header instead of the body -- the server checks it the same way.
  // A 409 carries "received": where the server wants the next chunk to start.
  startUpload( filename , size , batch ) {
    return this.post( "/api/uploads" , { filename: filename , size: size , batch: batch || null } );
  },
  async uploadChunk( uploadId , offset , blob ) {
    const response = await fetch( "/api/uploads/" + encodeURIComponent( uploadId ) + "/chunk?offset=" + offset , {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/octet-stream" , "X-CSRF-Token": this.csrfToken || "" },
      body: blob,
    } );
    let payload = {};
    try { payload = await response.json(); } catch ( parseError ) { payload = {}; }
    if ( !response.ok ) {
      const error = new Error( payload.error || response.statusText );
      error.status = response.status;
      error.received = payload.received;
      throw error;
    }
    return payload;
  },
  completeUpload( uploadId )   { return this.post( "/api/uploads/" + encodeURIComponent( uploadId ) + "/complete" ); },
  abortUpload( uploadId )      { return this.post( "/api/uploads/" + encodeURIComponent( uploadId ) + "/abort" ); },

  addYoutube( url )            { return this.post( "/api/jobs/youtube" , { url: url } ); },

  // Jobs: always the caller's own.
  async listJobs()             { return ( await this.request( "/api/jobs" ) ).jobs; },
  getJob( jobId )              { return this.request( "/api/jobs/" + jobId ); },
  cancelJob( jobId )           { return this.post( "/api/jobs/" + jobId + "/cancel" ); },
  retryJob( jobId )            { return this.post( "/api/jobs/" + jobId + "/retry" ); },
  deleteJob( jobId , deleteGoogle ) {
    return this.post( "/api/jobs/" + jobId + "/delete" , { delete_google: Boolean( deleteGoogle ) } );
  },
  restoreJob( jobId )          { return this.post( "/api/jobs/" + jobId + "/restore" ); },
  deleteBatch( batch , deleteGoogle ) {
    return this.post( "/api/batches/delete" , { batch: batch , delete_google: Boolean( deleteGoogle ) } );
  },
  setSlidesExcluded( jobId , numbers , excluded ) {
    return this.post( "/api/jobs/" + jobId + "/slides/exclude" , { slides: numbers , excluded: excluded } );
  },
  // box: [x0, y0, x1, y1] as fractions of the frame, or null for full frames.
  setCrop( jobId , box )       { return this.post( "/api/jobs/" + jobId + "/crop" , { box: box } ); },
  detectCrop( jobId )          { return this.post( "/api/jobs/" + jobId + "/crop/detect" ); },
  // Find more slides: an estimate from the saved scan, and running it.
  previewDetect( jobId , detect ) { return this.post( "/api/jobs/" + jobId + "/detect/preview" , { detect: detect } ); },
  redetectJob( jobId , detect )   { return this.post( "/api/jobs/" + jobId + "/redetect" , detect ); },
  // Every slide back in or out of the deck as detection chose.
  resetSlides( jobId )         { return this.post( "/api/jobs/" + jobId + "/slides/reset" ); },
  // sec: seconds into the video (snapped to a frame), or null for the
  // frame detection chose.
  setSlideTime( jobId , n , sec ) {
    return this.post( "/api/jobs/" + jobId + "/slides/" + n + "/time" , { sec: sec } );
  },
  setExcluded( jobId , n , excluded ) {
    return this.post( "/api/jobs/" + jobId + "/slides/" + n + "/exclude" , { excluded: excluded } );
  },
  deleteGslides( jobId )       { return this.post( "/api/jobs/" + jobId + "/gslides/delete" ); },
  // gslidesNew: make a separate Google deck instead of replacing the job's one.
  // formats: { pptx, pdf, gslides, gslides_new } -- each true or false.
  exportJob( jobId , formats ) {
    return this.post( "/api/jobs/" + jobId + "/export" , formats );
  },

  // A whole batch in one deck. With neither format ticked this only saves
  // the order and the videos left out.
  listCombined()               { return this.request( "/api/combined" ); },
  exportCombined( payload )    { return this.post( "/api/combined" , payload ); },
  deleteCombinedGslides( id )  { return this.post( "/api/combined/" + id + "/gslides/delete" ); },
  combinedPptxUrl( combo )     { return "/api/combined/" + combo.id + "/download/pptx"; },
  combinedPdfUrl( combo )      { return "/api/combined/" + combo.id + "/download/pdf"; },

  // URLs rather than calls: these are opened by <img> and download links.
  // ?r= changes when a job is re-run or cropped, and when a slide is moved
  // to another frame, so the long image cache is never stale.
  imageRev( job , n ) {
    const slide = ( job.slides || [] ).find( function ( item ) { return item.n === n; } );
    return job.run + ( slide && slide.v ? "." + slide.v : "" );
  },
  thumbUrl( job , n )          { return "/api/jobs/" + job.id + "/thumbs/" + n + "?r=" + this.imageRev( job , n ); },
  slideUrl( job , n )          { return "/api/jobs/" + job.id + "/slides/" + n + "?r=" + this.imageRev( job , n ); },
  // The uncropped capture -- the same picture as the thumbnail, full size.
  frameUrl( job , n )          { return "/api/jobs/" + job.id + "/frames/" + n + "?r=" + this.imageRev( job , n ); },
  // Any moment of the video, cut to the crop: a preview while re-timing.
  peekUrl( job , sec )         { return "/api/jobs/" + job.id + "/peek?t=" + sec.toFixed( 3 ); },
  // The video on YouTube, at a moment when given (whole seconds).
  sourceUrl( job , sec ) {
    const base = job.source_url;
    if ( !base || job.source_kind !== "youtube" ) return "";
    if ( sec === undefined ) return base;
    const url = new URL( base );
    url.searchParams.set( "t" , Math.floor( sec ) + "s" );
    return url.toString();
  },
  pptxUrl( job )               { return "/api/jobs/" + job.id + "/download/pptx"; },
  pdfUrl( job )                { return "/api/jobs/" + job.id + "/download/pdf"; },
  imagesUrl( job )             { return "/api/jobs/" + job.id + "/download/images"; },

  googleStatus()               { return this.request( "/api/google" ); },
  googleConnect()              { return this.post( "/api/google/connect" ); },
  googleDisconnect()           { return this.post( "/api/google/disconnect" ); },
  youtubeCookies()             { return this.request( "/api/youtube/cookies" ); },
  saveYoutubeCookies( text )   { return this.post( "/api/youtube/cookies" , { cookies: text } ); },
  importYoutubeCookies( browser ) { return this.post( "/api/youtube/cookies/import" , { browser: browser } ); },
  deleteYoutubeCookies()       { return this.post( "/api/youtube/cookies/delete" ); },

  // The app's Settings screen (app/core/settings.py). changes: { key: value | null },
  // where null puts a setting back to its default.
  getAppSettings()             { return this.request( "/api/owner/video-settings" ); },
  saveAppSettings( changes )   { return this.post( "/api/owner/video-settings" , { changes: changes } ); },
};
